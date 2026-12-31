//! A small, optional native warm-query client for the existing local AutoFind daemon.
//! No index files are opened and no Python process is started. Cold use remains run.py.
use std::env;
use std::fs::{File, OpenOptions, TryLockError};
use std::io::{self, Read, Write};
use std::net::{Ipv4Addr, SocketAddrV4, TcpStream};
use std::path::{Path, PathBuf};
use std::time::Duration;

const MAX_BODY: usize = 8 * 1024 * 1024;
const MAX_HEADERS: usize = 16 * 1024;
const MAX_QUERY: usize = 4096;

fn encode(s: &str) -> String {
    let mut out = String::new();
    const HEX: &[u8] = b"0123456789ABCDEF";
    for &b in s.as_bytes() {
        if b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.' | b'~') { out.push(b as char); }
        else { out.push('%'); out.push(HEX[(b >> 4) as usize] as char); out.push(HEX[(b & 15) as usize] as char); }
    }
    out
}

fn live_profile(home: &Path) -> bool {
    // Python msvcrt locks the first byte; std::fs exclusively locks the file.
    // Never create a lock on a read, and ignore stale app.port if unlocked.
    let Ok(file) = OpenOptions::new().read(true).write(true).open(home.join("app.lock")) else { return false; };
    match file.try_lock() {
        Ok(()) => { let _ = file.unlock(); false },
        Err(TryLockError::WouldBlock) => true,
        Err(_) => false,
    }
}

fn daemon_port(home: &Path) -> Result<u16, String> {
    if !live_profile(home) { return Err("AutoFind is not running for this profile; launch AutoFind-Turbo.cmd or use run.py search.".into()); }
    let mut file = File::open(home.join("app.port")).map_err(|_| "no active port file")?;
    let mut raw = String::new();
    (&mut file).take(32).read_to_string(&mut raw).map_err(|_| "invalid port file")?;
    raw.trim().parse::<u16>().ok().filter(|p| *p > 0).ok_or_else(|| "invalid port file".into())
}

fn parse_response(raw: &[u8], query: &str) -> Result<Vec<u8>, String> {
    let split = raw.windows(4).position(|w| w == b"\r\n\r\n").ok_or("invalid HTTP reply")?;
    if split > MAX_HEADERS { return Err("HTTP headers too large".into()); }
    let head = std::str::from_utf8(&raw[..split]).map_err(|_| "invalid HTTP headers")?;
    if head.lines().next().and_then(|line| line.split_whitespace().nth(1)) != Some("200") { return Err("local server rejected the request".into()); }
    let mut length = None;
    for line in head.lines().skip(1) {
        if let Some((key,value)) = line.split_once(':') {
            if key.eq_ignore_ascii_case("Content-Length") {
                if length.is_some() { return Err("duplicate Content-Length".into()); }
                length = Some(value.trim().parse::<usize>().map_err(|_| "invalid Content-Length")?);
            }
        }
    }
    let body = &raw[split+4..];
    if body.len() > MAX_BODY || length != Some(body.len()) { return Err("truncated or oversized reply".into()); }
    let parsed: serde_json::Value = serde_json::from_slice(body).map_err(|_| "invalid local JSON reply")?;
    if parsed.get("query").and_then(|x| x.as_str()) != Some(query.trim()) || parsed.get("hits").and_then(|x| x.as_array()).is_none() {
        return Err("response is not an AutoFind search result".into());
    }
    // Return the original JSON bytes, not a parsed/re-serialized float.
    // Re-serialization can change timestamps by an ULP.
    Ok(body.to_vec())
}

fn search(port: u16, query: &str, limit: u8, offset: u32) -> Result<Vec<u8>, String> {
    let mut sock = TcpStream::connect_timeout(&SocketAddrV4::new(Ipv4Addr::LOCALHOST, port).into(),Duration::from_millis(250))
        .map_err(|_| "local AutoFind daemon is unavailable")?;
    sock.set_read_timeout(Some(Duration::from_secs(5))).map_err(|e| e.to_string())?;
    sock.set_write_timeout(Some(Duration::from_secs(2))).map_err(|e| e.to_string())?;
    // Hardcoded local address and endpoint, no redirects/proxy/external destinations.
    write!(sock,"GET /api/search?q={}&limit={limit}&offset={offset} HTTP/1.0\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\nAccept: application/json\r\n\r\n", encode(query)).map_err(|e| e.to_string())?;
    let mut raw = Vec::new();
    sock.take((MAX_BODY+MAX_HEADERS+5) as u64).read_to_end(&mut raw).map_err(|e| e.to_string())?;
    parse_response(&raw,query)
}

fn run() -> Result<(), String> {
    let mut home = env::var_os("AUTOFIND_HOME").map(PathBuf::from)
        .or_else(|| env::current_exe().ok().and_then(|p| p.parent().map(|d| d.join(".qa-user-home"))))
        .ok_or("cannot locate profile; pass --home")?;
    let mut limit = 10u8;
    let mut offset = 0u32;
    let mut query = Vec::new();
    let mut args = env::args().skip(1);
    let mut positional = false;
    while let Some(arg) = args.next() {
        if positional { query.push(arg); continue; }
        match arg.as_str() {
            "--help" | "-h" => { println!("AutoFind-query.exe [--home PATH] [--limit 1..50] [--offset N] [--] QUERY\nJSON search using the running local daemon. For offline search: run.py search."); return Ok(()); }
            "--home" => home = PathBuf::from(args.next().ok_or("--home needs a path")?),
            "--limit" => { limit=args.next().ok_or("--limit needs a value")?.parse().map_err(|_| "invalid limit")?; if !(1..=50).contains(&limit) { return Err("limit must be 1..50".into()); } }
            "--offset" => offset=args.next().ok_or("--offset needs a value")?.parse().map_err(|_| "invalid offset")?,
            "--" => positional=true,
            flag if flag.starts_with("--") => return Err(format!("unknown option: {flag}")),
            _ => query.push(arg),
        }
    }
    let query=query.join(" ");
    let query=query.trim();
    if query.is_empty() || query.len() > MAX_QUERY { return Err("query must contain 1..4096 UTF-8 bytes".into()); }
    let response=search(daemon_port(&home)?,query,limit,offset)?;
    let stdout=io::stdout();
    let mut out=stdout.lock();
    out.write_all(&response).map_err(|e| e.to_string())?;
    writeln!(out).map_err(|e| e.to_string())
}

fn main() { if let Err(message)=run() { eprintln!("AutoFind-query: {message}"); std::process::exit(2); } }

#[cfg(test)]
mod tests {
    use super::*;
    #[test] fn exact_url_encoding() { assert_eq!(encode("а email+a?\r\n"),"%D0%B0%20email%2Ba%3F%0D%0A"); }
    #[test] fn reply_validation() {
        let body=br#"{"query":"safe","hits":[]}"#;
        let mut raw=format!("HTTP/1.0 200 OK\r\nContent-Length: {}\r\n\r\n",body.len()).into_bytes(); raw.extend(body);
        assert_eq!(parse_response(&raw,"safe").unwrap(), body); assert!(parse_response(&raw,"other").is_err());
        raw.pop(); assert!(parse_response(&raw,"safe").is_err());
    }
}
