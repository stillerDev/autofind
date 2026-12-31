"""Committed external index mutations cannot return stale cached HTTP JSON."""

from urllib.parse import urlencode

from core import api, vault
from core.embed import HashingEmbedder
from core.store import Store
from tests.test_api_writes import ApiFixture


class ExternalResponseCacheTests(ApiFixture):
    def setUp(self):
        vault.install(None)  # this fixture is intentionally unsealed

    def test_exact_url_observes_insert_update_delete_from_other_store(self):
        query = "/api/search?" + urlencode({"q": "content:uniquekeyalpha", "sort": "name"})
        other_query = "/api/search?" + urlencode({"q": "content:uniquekeybeta", "sort": "name"})
        self.assertEqual(self._request("GET", query)[1]["total"], 0)
        self.assertEqual(self._request("GET", query)[1]["total"], 0)
        with api.STATE.search_lock:
            self.assertTrue(api.STATE.search_cache)
        embedder = HashingEmbedder()
        path = str(self.root / "external.txt")
        with Store(self.db, embedder.name, embedder.dim) as writer:
            file_id = writer.upsert_file(path, 123, 123, "external-a", "text")
            writer.replace_chunks(file_id, "uniquekeyalpha")
            writer.commit()
            self.assertEqual(self._request("GET", query)[1]["total"], 1)
            self.assertEqual(self._request("GET", query)[1]["total"], 1)
            self.assertEqual(self._request("GET", other_query)[1]["total"], 0)
            writer.upsert_file(path, 124, 124, "external-b", "text")
            writer.replace_chunks(file_id, "uniquekeybeta")
            writer.commit()
            self.assertEqual(self._request("GET", query)[1]["total"], 0)
            self.assertEqual(self._request("GET", other_query)[1]["total"], 1)
            writer.drop_file(file_id)
            writer.commit()
            self.assertEqual(self._request("GET", other_query)[1]["total"], 0)


def test_response_stamp_is_connection_local_and_disables_vault(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_GENERATION_CLOCK", "0")  # legacy connection-local fallback
    vault.install(None)
    path = tmp_path / "index.db"
    e = HashingEmbedder()
    with Store(path, e.name, e.dim) as writer:
        writer.commit()
        with (
            Store(path, e.name, e.dim, readonly=True) as a,
            Store(path, e.name, e.dim, readonly=True) as b,
        ):
            a_stamp = api._response_cache_stamp(a)
            assert a_stamp is not None
            assert a_stamp == api._response_cache_stamp(a)
            assert a_stamp != api._response_cache_stamp(b)
            writer.save_search_query("normal history")
            writer.commit()
            assert a_stamp != api._response_cache_stamp(a)
            vault.install(vault.Vault(b"z" * 32))
            try:
                assert api._response_cache_stamp(a) is None
            finally:
                vault.install(None)
