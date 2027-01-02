"""Experimental Indra ORT conversion/mmap comparison; never modifies source models."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict
from pathlib import Path

import psutil

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
MODES = ("onnx", "ort", "mmap", "direct")


def options(ort, threads, mode):
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = threads
    opts.inter_op_num_threads = 1
    opts.enable_cpu_mem_arena = False
    opts.log_severity_level = 3
    if mode in ("mmap", "direct"):
        opts.add_session_config_entry("session.use_memory_mapped_ort_model", "1")
    if mode == "direct":
        opts.add_session_config_entry("session.use_ort_model_bytes_for_initializers", "1")
    return opts


def threads():
    return max(2, min(4, (os.cpu_count() or 4) // 2))


def digest_file(path: Path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def convert(pack: Path, dest: Path):
    import onnxruntime as ort

    from core.ocr import indra

    reason = indra.verify_pack(pack)
    if reason is not None:
        raise ValueError(f"source is not the pinned Indra pack: {reason}")
    if dest.exists():
        raise FileExistsError("conversion requires a new experimental directory")
    dest.mkdir()
    source_rows = []
    began = time.perf_counter()
    for name in indra.PACK_FILES:
        if not name.endswith(".onnx"):
            continue
        src = pack / name
        output = dest / src.with_suffix(".ort").name
        opt = options(ort, threads(), "onnx")
        opt.optimized_model_filepath = str(output)
        opt.add_session_config_entry("session.save_model_format", "ORT")
        session = ort.InferenceSession(str(src), sess_options=opt, providers=["CPUExecutionProvider"])
        assert session.get_providers() == ["CPUExecutionProvider"]
        del session
        assert output.stat().st_size > 0
        source_rows.append({"name": name, "source_sha": digest_file(src), "size": src.stat().st_size,
                            "ort_sha": digest_file(output), "ort_size": output.stat().st_size})
    assert indra.verify_pack(pack) is None
    manifest = {"runtime": ort.__version__, "build": ort.get_build_info(),
                "models": source_rows, "conversion_s": round(time.perf_counter()-began, 3)}
    from core.ocr.indra_ort import qualification_fields
    manifest.update(qualification_fields(manifest))
    return manifest


def json_digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def arrays_digest(values):
    import numpy as np
    return {
        name: {"dtype": str(value.dtype), "shape": list(value.shape),
               "sha": hashlib.sha256(memoryview(np.ascontiguousarray(value)).cast("B")).hexdigest()}
        for name, value in values.items()
    }


def emit(path, value):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=True), encoding="utf-8")
    tmp.replace(path)


def wait_marker(path: Path):
    deadline = time.monotonic() + 180
    while not path.exists():
        if time.monotonic() > deadline:
            raise TimeoutError(f"gate timeout: {path.name}")
        time.sleep(.025)


def worker(args):
    import onnxruntime as ort

    from core import ocr
    from core.ocr import indra

    pack, cache = args.pack, args.cache
    assert indra.verify_pack(pack) is None
    manifest = json.loads((cache / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["runtime"] == ort.__version__
    artifacts = {m["name"]: m for m in manifest["models"]}
    for name, record in artifacts.items():
        path = cache / Path(name).with_suffix(".ort").name
        assert digest_file(path) == record["ort_sha"] and digest_file(pack / name) == record["source_sha"]
    mode = args.mode
    folder = args.gates
    worker_id = args.worker
    baseline = indra._session
    original_run = indra._run
    original_recognize = indra.Engine.recognize
    session_names = {}
    created = []
    fallback = []
    graph_records = []
    line_records = []

    def loader(path, num_threads):
        started = time.perf_counter()
        if mode == "onnx":
            session = baseline(path, num_threads)
        else:
            converted = cache / path.with_suffix(".ort").name
            try:
                session = ort.InferenceSession(str(converted), sess_options=options(ort, num_threads, mode),
                                               providers=["CPUExecutionProvider"])
                assert session.get_providers() == ["CPUExecutionProvider"]
            except Exception as exc:
                # A failed format/path/runtime is not silently counted as an
                # optimized session. Use the original ONNX for this model and
                # report the rejected mode rather than losing OCR capability.
                fallback.append({"name": path.name, "error": str(exc)[:300]})
                session = baseline(path, num_threads)
        session_names[id(session)] = path.name
        created.append({"name": path.name, "seconds": round(time.perf_counter()-started, 5)})
        return session

    def trace(session, feed):
        out = original_run(session, feed)
        graph_records.append({"model": session_names[id(session)], "inputs": arrays_digest(feed),
                              "outputs": arrays_digest(out)})
        return out

    def recognize(self, page, boxes, vertical):
        out = original_recognize(self, page, boxes, vertical)
        line_records.append(out)
        return out

    indra._session = loader
    indra._run = trace
    indra.Engine.recognize = recognize
    emit(folder / f"ready-{worker_id}.json", {"runtime": ort.__version__})
    wait_marker(folder / "load")
    started = time.perf_counter()
    core = indra._core()
    assert core._lazy_recognizers is None
    assert len(created) == 7
    emit(folder / f"loaded-{worker_id}.json", {"seconds": round(time.perf_counter()-started, 5),
                                             "models": created, "fallback": fallback})
    wait_marker(folder / "infer")
    payloads = []
    timings = []
    for name in ("latin", "cjk", "rtl", "world", "mixed", "mixed"):
        line_records.clear()
        graph_records.clear()
        start = time.perf_counter()
        result = ocr.ocr_image(args.corpus / (name+".png"), preferred="indra", cjk=False)
        timings.append({"name": name, "seconds": round(time.perf_counter()-start, 5)})
        assert result.text.strip() and result.engine == "indra"
        payloads.append({"page": name, "ocr": asdict(result), "lines": line_records[:],
                         "graphs": graph_records[:]})
    assert payloads[-1] == payloads[-2], "repeat OCR changed"
    emit(folder / f"done-{worker_id}.json", {"pages": payloads, "timings": timings,
                                            "fingerprint": json_digest(payloads),
                                            "fallback": fallback})
    wait_marker(folder / "finish")


def process_memory(processes):
    totals = [0, 0, 0]
    for handle in processes:
        proc = psutil.Process(handle.pid)
        for child in [proc, *proc.children(recursive=True)]:
            try:
                m = child.memory_full_info()
                totals[0] += m.rss
                totals[1] += m.uss
                totals[2] += m.private  # Windows PROCESS_MEMORY_COUNTERS_EX.PrivateUsage
            except psutil.NoSuchProcess:
                pass
    return [round(x/2**20, 2) for x in totals]


def mapped_model_files(processes):
    result = []
    for handle in processes:
        try:
            maps = psutil.Process(handle.pid).memory_maps(grouped=True)
            selected = {Path(x.path).name: round(x.rss/2**20, 2)
                        for x in maps if x.path.lower().endswith(".ort")}
            result.append(selected)
        except psutil.Error as exc:
            result.append({"error": str(exc)})
    return result


def compare(expected, observed):
    if expected == observed:
        return []
    mismatch = []
    for i, (a, b) in enumerate(zip(expected["pages"], observed["pages"])):
        if a["ocr"] != b["ocr"] or a["lines"] != b["lines"]:
            mismatch.append(f"page {i} {a['page']}: OCR or confidence differs")
        if len(a["graphs"]) != len(b["graphs"]):
            mismatch.append(f"page {i} {a['page']}: graph call count differs")
        for j, (ga, gb) in enumerate(zip(a["graphs"], b["graphs"])):
            if ga["model"] != gb["model"] or ga["inputs"] != gb["inputs"]:
                mismatch.append(f"page {i} graph {j}: input/routing differs")
            elif ga["outputs"] != gb["outputs"]:
                different = sorted({*ga["outputs"], *gb["outputs"]})
                different = [name for name in different if ga["outputs"].get(name) != gb["outputs"].get(name)]
                mismatch.append(f"page {i} graph {j} {ga['model']}: output {different} differs")
    if len(expected["pages"]) != len(observed["pages"]):
        mismatch.append("page count differs")
    return mismatch


def arm(args, mode, n, root, cache, corpus, label):
    folder = root / label
    folder.mkdir()
    processes = []
    logs = []
    for i in range(n):
        home = folder / f"home-{i}"
        home.mkdir()
        env = {k:v for k,v in os.environ.items() if not k.startswith("AUTOFIND_")}
        env.update(AUTOFIND_HOME=str(home), AUTOFIND_INDRA_PACK_DIR=str(args.pack),
                   AUTOFIND_LAZY_INDRA_RECOGNIZERS="0", AUTOFIND_BOUNDED_INDRA_CJK_BATCH="1",
                   AUTOFIND_EMBEDDER="hashing", OMP_NUM_THREADS="2", OPENBLAS_NUM_THREADS="2",
                   MKL_NUM_THREADS="2", PYTHONHASHSEED="0")
        log = (folder/f"worker-{i}.log").open("wb")
        logs.append(log)
        processes.append(subprocess.Popen(
            [sys.executable, __file__, "--pack", str(args.pack), "--cache", str(cache),
             "--corpus", str(corpus), "--gates", str(folder), "--worker", str(i),
             "--mode", mode], env=env, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT))

    def stage_wait(marker):
        deadline = time.monotonic()+120
        peak = [0,0,0]
        while True:
            if any(p.poll() is not None for p in processes):
                tail = [(folder/f"worker-{i}.log").read_text(encoding="utf-8", errors="replace")[-2000:] for i in range(n)]
                raise RuntimeError(f"worker exited: {tail}")
            peak[:] = map(max, peak, process_memory(processes))
            paths = [folder/f"{marker}-{i}.json" for i in range(n)]
            if all(p.is_file() for p in paths):
                return peak, [json.loads(p.read_text(encoding="utf-8")) for p in paths]
            if time.monotonic() > deadline:
                raise TimeoutError(marker)
            time.sleep(.025)

    def stable():
        samples = []
        for _ in range(3):
            samples.append(process_memory(processes))
            time.sleep(.08)
        return [round(statistics.median(x[i] for x in samples),2) for i in range(3)]

    try:
        _, _ = stage_wait("ready")
        before = stable()
        (folder/"load").touch()
        init_peak, init = stage_wait("loaded")
        loaded_memory = stable()
        loaded_maps = mapped_model_files(processes)
        (folder/"infer").touch()
        inf_peak, done = stage_wait("done")
        after = stable()
        after_maps = mapped_model_files(processes)
        same = all(row["fingerprint"] == done[0]["fingerprint"] for row in done)
        row = {"mode": mode, "processes": n, "label": label,
               "metrics": ["WS_MiB", "USS_MiB", "private_commit_MiB"],
               "before": before, "init_peak": init_peak, "loaded": loaded_memory,
               "inference_peak": inf_peak, "after": after,
               "loaded_maps": loaded_maps, "after_maps": after_maps,
               "init_seconds": [r["seconds"] for r in init],
               "infer_seconds": [round(sum(t["seconds"] for t in r["timings"]),4) for r in done],
               "parity_between_workers": same, "fingerprint": done[0]["fingerprint"],
               "fallbacks": [r["fallback"] for r in done]}
        return row, done[0]
    finally:
        (folder/"finish").touch()
        for p in processes:
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.terminate()
                p.wait(timeout=5)
        for f in logs:
            f.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--pack", type=Path, required=True)
    parser.add_argument("--counts", default="1,2")
    parser.add_argument("--modes", default="onnx,ort,mmap,direct")
    parser.add_argument("--cache", type=Path)
    parser.add_argument("--convert-only", action="store_true")
    parser.add_argument("--qualify", action="store_true", help="prove and qualify a retained exact local cache")
    parser.add_argument("--corpus", type=Path)
    parser.add_argument("--gates", type=Path)
    parser.add_argument("--worker", type=int)
    parser.add_argument("--mode", choices=MODES)
    args = parser.parse_args()
    args.pack = args.pack.resolve()
    if args.convert_only:
        assert args.cache is not None
        manifest = convert(args.pack, args.cache)
        emit(args.cache/"manifest.json", manifest)
        return
    if args.worker is not None:
        worker(args)
        return
    from tools.bench_indra_lazy_recognizers import fixtures

    with tempfile.TemporaryDirectory(prefix="af-indra-ort-") as directory:
        root = Path(directory)
        # Any configuration discovered during local conversion stays isolated.
        os.environ["AUTOFIND_HOME"] = directory
        if args.cache is not None:
            cache = args.cache.resolve()
            manifest = json.loads((cache/"manifest.json").read_text(encoding="utf-8"))
        else:
            assert not args.qualify, "qualification must target a retained cache"
            cache = root/"ort"
            env = dict(os.environ, OPENBLAS_NUM_THREADS="2", OMP_NUM_THREADS="2", MKL_NUM_THREADS="2")
            subprocess.run([sys.executable, __file__, "--pack", str(args.pack),
                            "--cache", str(cache), "--convert-only"], check=True, env=env, cwd=ROOT)
            manifest = json.loads((cache/"manifest.json").read_text(encoding="utf-8"))
        print(json.dumps({"conversion": manifest}), flush=True)
        corpus = root/"images"
        fixtures(corpus)
        ref = None
        candidates_qualified = []
        for n in map(int, args.counts.split(",")):
            assert n in (1,2)
            for i, mode in enumerate(args.modes.split(",")):
                assert mode in MODES
                row, result = arm(args, mode, n, root, cache, corpus, f"arm-{n}-{i}")
                if ref is None:
                    assert mode == "onnx"
                    ref = result
                row["differences"] = compare(ref,result)
                row["mapping_proved"] = (
                    mode == "direct" and all(len(m) == 7 and "error" not in m for m in row["after_maps"])
                )
                row["qualified_fixture"] = (not row["differences"] and row["parity_between_workers"]
                                             and not any(row["fallbacks"])
                                             and (mode != "direct" or row["mapping_proved"]))
                row["fixture_fallback"] = None if row["qualified_fixture"] else "onnx"
                if mode == "direct":
                    candidates_qualified.append(row["qualified_fixture"])
                print(json.dumps(row), flush=True)
                if mode in ("onnx", "ort") and row["differences"]:
                    # A different optimized graph cannot be qualified by
                    # changing how its bytes are read. Keep ONNX and stop.
                    print(json.dumps({"stopped": "raw graph or OCR parity mismatch",
                                      "fallback": "onnx"}), flush=True)
                    return

        if args.qualify:
            from core.ocr.indra_ort import QUALIFICATION, qualification_fields
            fields = qualification_fields(manifest)
            if (ref is None or ref["fingerprint"] != QUALIFICATION or not fields
                    or not candidates_qualified or not all(candidates_qualified)):
                raise ValueError("the retained cache did not match the exact qualification fixture")
            manifest.update(fields)
            emit(cache/"manifest.json", manifest)
            print(json.dumps({"qualified_retained_cache": True, "fixture": QUALIFICATION}), flush=True)


if __name__ == "__main__":
    main()
