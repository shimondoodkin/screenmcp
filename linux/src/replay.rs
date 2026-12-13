//! Replay protection for relay commands.
//!
//! The worker replays commands it believes are unacked when the phone reconnects (it
//! does so after every SSE wake-up), so one command can arrive twice. Running a click
//! or `type` twice is harmful. We keep the last few responses keyed by
//! (id, cmd, params): a repeat is answered from the cache instead of being run again.
//! Keying on cmd+params too (not only id) means a restarted worker that reuses ids
//! still gets new commands executed. The highest acked id is sent as `last_ack` on
//! reconnect so the worker can skip replays in the first place. Entries expire after
//! `MAX_AGE`: replays come right after a reconnect, and an old entry could otherwise
//! answer a new command from a restarted worker that reused the id with a stale result.
//! Same logic as python-cli/screenmcp_desktop.py `handle_command`.

use serde_json::Value;
use std::collections::VecDeque;
use std::sync::atomic::{AtomicI64, Ordering};
use std::sync::Mutex;
use std::time::{Duration, Instant};

const RECENT_COMMANDS: usize = 64;
/// Big results (screenshots, trees) come from read-only commands; re-running those on a
/// replay is harmless, so they are not kept in memory.
const MAX_CACHED_RESPONSE: usize = 64 * 1024;
const MAX_AGE: Duration = Duration::from_secs(600);

static LAST_ACK: AtomicI64 = AtomicI64::new(0);
static RECENT: Mutex<VecDeque<(String, Value, Instant)>> = Mutex::new(VecDeque::new());

/// Highest command id we have acked, for the `last_ack` field of the auth message.
pub fn last_ack() -> i64 {
    LAST_ACK.load(Ordering::SeqCst)
}

/// Identity of a command for duplicate detection.
pub fn key(id: i64, cmd: &str, params: Option<&Value>) -> String {
    let p = params.map(|p| p.to_string()).unwrap_or_default();
    format!("{id}\u{0}{cmd}\u{0}{p}")
}

/// The response we sent last time, if this exact command already ran.
pub fn cached_response(key: &str) -> Option<Value> {
    let recent = RECENT.lock().ok()?;
    recent
        .iter()
        .find(|(k, _, at)| k == key && at.elapsed() < MAX_AGE)
        .map(|(_, v, _)| v.clone())
}

/// Remember a command's response and advance `last_ack`.
pub fn record(id: i64, key: String, response: &Value) {
    let small = response.to_string().len() <= MAX_CACHED_RESPONSE;
    if let (true, Ok(mut recent)) = (small, RECENT.lock()) {
        recent.push_back((key, response.clone(), Instant::now()));
        while recent.len() > RECENT_COMMANDS {
            recent.pop_front();
        }
    }
    // A lower id we have not seen means the worker restarted and its ids reset.
    let prev = LAST_ACK.load(Ordering::SeqCst);
    LAST_ACK.store(if id < prev { id } else { prev.max(id) }, Ordering::SeqCst);
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn replayed_command_hits_cache_and_new_params_do_not() {
        let p = json!({"x": 1});
        let k = key(900_001, "click", Some(&p));
        assert!(cached_response(&k).is_none());
        record(900_001, k.clone(), &json!({"id": 900_001, "status": "ok"}));
        assert_eq!(cached_response(&k).unwrap()["status"], "ok");
        assert!(cached_response(&key(900_001, "click", Some(&json!({"x": 2})))).is_none());
        assert_eq!(last_ack(), 900_001);
        record(3, key(3, "type", None), &json!({}));
        assert_eq!(last_ack(), 3);
        let big = json!({"image": "x".repeat(MAX_CACHED_RESPONSE)});
        let kb = key(4, "screenshot", None);
        record(4, kb.clone(), &big);
        assert!(cached_response(&kb).is_none());
    }
}
