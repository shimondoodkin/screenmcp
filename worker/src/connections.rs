use std::collections::HashMap;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use std::time::Duration;

use tokio::sync::{broadcast, mpsc, watch, RwLock};
use tokio::time::Instant;
use tracing::{info, warn};

use crate::protocol::ClientVersion;

/// In-memory connection registry for routing commands between controllers and phones.
pub struct Connections {
    /// Phone senders: device_id -> channel to send commands to the phone
    /// Phone senders: device_id -> (registration id, channel to send commands to the phone)
    phones: RwLock<HashMap<String, (u64, mpsc::Sender<String>)>>,
    /// Source of phone registration ids, so a replaced connection can't unregister its successor
    next_phone_id: AtomicU64,
    /// Controller senders: device_id -> list of channels to send responses/events to controllers
    controllers: RwLock<HashMap<String, Vec<mpsc::Sender<String>>>>,
    /// Broadcast channel for command responses: (device_id, cmd_id, response_json)
    response_tx: broadcast::Sender<(String, i64, String)>,
    /// Track last disconnect time per device_id to enforce cooldown
    last_disconnect: RwLock<HashMap<String, Instant>>,
    /// SSE client senders: device_id -> (registration id, channel to push SSE events)
    sse_clients: RwLock<HashMap<String, (u64, mpsc::Sender<String>)>>,
    /// Source of SSE registration ids, so a replaced stream can't unregister its successor
    next_sse_id: AtomicU64,
    /// Version info per connection: device_id -> ClientVersion
    versions: RwLock<HashMap<String, ClientVersion>>,
    /// Drain signal: `Some(spread)` once a drain has started. Every live connection
    /// closes at a random moment within `spread`, so clients reconnect (through the
    /// load balancer, to another worker) a few at a time instead of all at once.
    drain_tx: watch::Sender<Option<Duration>>,
}

/// Live connection counts, reported by GET /internal/stats.
#[derive(Debug, Clone, Copy, serde::Serialize)]
pub struct ConnectionCounts {
    pub phones: usize,
    pub controllers: usize,
    pub sse: usize,
}

impl Connections {
    /// Minimum seconds between disconnect and next connect for same device_id.
    const RECONNECT_COOLDOWN_SECS: u64 = 3;

    pub fn new() -> Arc<Self> {
        let (response_tx, _) = broadcast::channel(256);
        Arc::new(Self {
            phones: RwLock::new(HashMap::new()),
            next_phone_id: AtomicU64::new(1),
            controllers: RwLock::new(HashMap::new()),
            response_tx,
            last_disconnect: RwLock::new(HashMap::new()),
            sse_clients: RwLock::new(HashMap::new()),
            next_sse_id: AtomicU64::new(1),
            versions: RwLock::new(HashMap::new()),
            drain_tx: watch::channel(None).0,
        })
    }

    /// Register a phone connection. Replaces any existing connection for this device_id:
    /// the old connection's channel is dropped, its receiver yields None, and it closes.
    /// Returns the registration id (pass it to `unregister_phone`) and the command receiver.
    pub async fn register_phone(&self, device_id: &str) -> (u64, mpsc::Receiver<String>) {
        let (tx, rx) = mpsc::channel(64);
        let id = self.next_phone_id.fetch_add(1, Ordering::Relaxed);
        if let Some((_, old)) = self.phones.write().await.insert(device_id.to_string(), (id, tx)) {
            if !old.is_closed() {
                warn!(device_id, "replacing existing phone connection");
            }
        }
        info!(device_id, "phone registered in connection registry");

        // Notify controllers that phone is connected
        self.notify_controllers(device_id, "phone_status", true).await;

        (id, rx)
    }

    /// Unregister the phone connection with this registration id. Does nothing if a
    /// newer connection replaced it (or it was evicted). Returns true if it was current.
    pub async fn unregister_phone(&self, device_id: &str, id: u64) -> bool {
        {
            let mut phones = self.phones.write().await;
            if phones.get(device_id).map(|(current, _)| *current) != Some(id) {
                return false;
            }
            phones.remove(device_id);
        }
        self.last_disconnect.write().await.insert(device_id.to_string(), Instant::now());
        info!(device_id, "phone unregistered from connection registry");

        // Notify controllers that phone disconnected
        self.notify_controllers(device_id, "phone_status", false).await;
        true
    }

    /// Drop this worker's phone connection for device_id because the device connected
    /// on another worker. The connection closes itself. Returns true if there was one.
    pub async fn evict_phone(&self, device_id: &str) -> bool {
        let evicted = self.phones.write().await.remove(device_id).is_some();
        if evicted {
            info!(device_id, "phone evicted: connected on another worker");
        }
        evicted
    }

    /// Drop this worker's SSE stream for device_id (it reconnected on another worker).
    pub async fn evict_sse(&self, device_id: &str) -> bool {
        self.sse_clients.write().await.remove(device_id).is_some()
    }

    /// Check if a phone is currently connected for this device_id.
    pub async fn is_phone_connected(&self, device_id: &str) -> bool {
        self.phones.read().await.contains_key(device_id)
    }

    /// Register a controller connection. Returns an mpsc::Receiver for events/responses.
    pub async fn register_controller(&self, device_id: &str) -> mpsc::Receiver<String> {
        let (tx, rx) = mpsc::channel(64);
        self.controllers
            .write()
            .await
            .entry(device_id.to_string())
            .or_default()
            .push(tx);
        info!(device_id, "controller registered in connection registry");
        rx
    }

    /// Unregister a specific controller (by matching the sender).
    pub async fn unregister_controller(&self, device_id: &str, rx_ptr: usize) {
        let mut controllers = self.controllers.write().await;
        if let Some(senders) = controllers.get_mut(device_id) {
            senders.retain(|tx| {
                // Use pointer identity to find the right sender
                let ptr = tx as *const _ as usize;
                ptr != rx_ptr
            });
            if senders.is_empty() {
                controllers.remove(device_id);
            }
        }
        info!(device_id, "controller unregistered from connection registry");
    }

    /// Send a command to the phone for this device_id. Returns false if phone not connected.
    pub async fn send_to_phone(&self, device_id: &str, message: &str) -> bool {
        let phones = self.phones.read().await;
        if let Some((_, tx)) = phones.get(device_id) {
            match tx.send(message.to_string()).await {
                Ok(_) => true,
                Err(_) => {
                    warn!(device_id, "failed to send to phone — channel closed");
                    false
                }
            }
        } else {
            false
        }
    }

    /// Notify that a response was received from a phone (broadcast to waiting controllers).
    pub fn notify_response(&self, device_id: &str, cmd_id: i64, response_json: &str) {
        let _ = self
            .response_tx
            .send((device_id.to_string(), cmd_id, response_json.to_string()));
    }

    /// Subscribe to response notifications.
    pub fn subscribe_responses(&self) -> broadcast::Receiver<(String, i64, String)> {
        self.response_tx.subscribe()
    }

    /// Register an SSE client for a device_id. Returns its registration id (pass it to
    /// `unregister_sse`) and a Receiver for events.
    /// Replaces any existing SSE connection for the same device_id.
    pub async fn register_sse(&self, device_id: &str) -> (u64, mpsc::Receiver<String>) {
        let (tx, rx) = mpsc::channel(64);
        let id = self.next_sse_id.fetch_add(1, Ordering::Relaxed);
        let mut clients = self.sse_clients.write().await;
        if clients.contains_key(device_id) {
            warn!(device_id, "replacing existing SSE connection");
        }
        clients.insert(device_id.to_string(), (id, tx));
        info!(device_id, "SSE client registered");
        (id, rx)
    }

    /// Unregister the SSE client with this registration id. Does nothing if a newer
    /// connection has replaced it: a replaced stream ends after its successor registered,
    /// and removing by device_id alone would drop the successor too.
    /// Returns true if this registration was the current one.
    pub async fn unregister_sse(&self, device_id: &str, id: u64) -> bool {
        let mut clients = self.sse_clients.write().await;
        if clients.get(device_id).map(|(current, _)| *current) == Some(id) {
            clients.remove(device_id);
            info!(device_id, "SSE client unregistered");
            true
        } else {
            false
        }
    }

    /// Send an SSE event to a specific device. Returns true if sent.
    pub async fn send_sse_event(&self, device_id: &str, event_json: &str) -> bool {
        let clients = self.sse_clients.read().await;
        if let Some((_, tx)) = clients.get(device_id) {
            tx.try_send(event_json.to_string()).is_ok()
        } else {
            false
        }
    }

    /// Store the version info for a connected device.
    pub async fn set_version(&self, device_id: &str, version: ClientVersion) {
        info!(device_id, %version, "storing client version");
        self.versions.write().await.insert(device_id.to_string(), version);
    }

    /// Get the stored version for a device, if any.
    pub async fn get_version(&self, device_id: &str) -> Option<ClientVersion> {
        self.versions.read().await.get(device_id).cloned()
    }

    /// Remove version info when a device disconnects.
    pub async fn remove_version(&self, device_id: &str) {
        self.versions.write().await.remove(device_id);
    }

    /// Send a message to all controllers watching this device_id.
    async fn notify_controllers(&self, device_id: &str, event_type: &str, connected: bool) {
        self.send_to_controllers(device_id, &phone_status_event(event_type, connected)).await;
    }

    /// Send a raw event to every local controller watching this device_id.
    pub async fn send_to_controllers(&self, device_id: &str, msg: &str) {
        let controllers = self.controllers.read().await;
        if let Some(senders) = controllers.get(device_id) {
            for tx in senders {
                let _ = tx.send(msg.to_string()).await;
            }
        }
    }

    /// True if a live controller on this worker watches device_id. Prunes
    /// senders whose connection has ended.
    pub async fn has_live_controllers(&self, device_id: &str) -> bool {
        let mut controllers = self.controllers.write().await;
        let Some(senders) = controllers.get_mut(device_id) else { return false };
        senders.retain(|tx| !tx.is_closed());
        if senders.is_empty() {
            controllers.remove(device_id);
            false
        } else {
            true
        }
    }

    /// Live connection counts on this worker.
    pub async fn counts(&self) -> ConnectionCounts {
        let phones = self.phones.read().await.values().filter(|(_, tx)| !tx.is_closed()).count();
        let controllers = self
            .controllers
            .read()
            .await
            .values()
            .map(|v| v.iter().filter(|tx| !tx.is_closed()).count())
            .sum();
        let sse = self.sse_clients.read().await.values().filter(|(_, tx)| !tx.is_closed()).count();
        ConnectionCounts { phones, controllers, sse }
    }

    /// Start draining: every connection closes at a random moment within `spread`.
    /// Calling it again with a shorter spread speeds the drain up.
    pub fn start_drain(&self, spread: Duration) {
        info!(spread_secs = spread.as_secs(), "drain started");
        self.drain_tx.send_replace(Some(spread));
    }

    pub fn is_draining(&self) -> bool {
        self.drain_tx.borrow().is_some()
    }

    /// Resolves when the connection identified by `seed` should close because
    /// of a drain. Never resolves if no drain starts.
    pub fn drain_signal(&self, seed: &str) -> impl std::future::Future<Output = ()> + Send + 'static {
        let mut rx = self.drain_tx.subscribe();
        let seed = seed.to_string();
        async move {
            loop {
                let spread = *rx.borrow_and_update();
                if let Some(spread) = spread {
                    tokio::time::sleep(jitter(&seed, spread)).await;
                    return;
                }
                if rx.changed().await.is_err() {
                    std::future::pending::<()>().await;
                }
            }
        }
    }
}

/// The `phone_status` event controllers receive when the phone (dis)connects.
pub fn phone_status_event(event_type: &str, connected: bool) -> String {
    serde_json::json!({ "type": event_type, "connected": connected }).to_string()
}

/// A pseudo-random delay in [0, spread), different per connection.
fn jitter(seed: &str, spread: Duration) -> Duration {
    use std::hash::{Hash, Hasher};
    let ms = spread.as_millis() as u64;
    if ms == 0 {
        return Duration::ZERO;
    }
    let mut h = std::collections::hash_map::DefaultHasher::new();
    seed.hash(&mut h);
    std::time::SystemTime::now().hash(&mut h);
    Duration::from_millis(h.finish() % ms)
}

#[cfg(test)]
mod tests {
    use super::*;

    /// A replaced SSE stream ends after its successor registered. Its cleanup must not
    /// unregister the successor, or the device stops receiving wake-up events.
    #[tokio::test]
    async fn replaced_sse_stream_does_not_unregister_its_successor() {
        let c = Connections::new();
        let (old_id, mut old_rx) = c.register_sse("dev").await;
        let (new_id, mut new_rx) = c.register_sse("dev").await;
        assert!(old_rx.recv().await.is_none(), "old stream's channel closes when replaced");

        assert!(!c.unregister_sse("dev", old_id).await, "old cleanup is a no-op");
        assert!(c.send_sse_event("dev", "hello").await);
        assert_eq!(new_rx.recv().await.as_deref(), Some("hello"));

        assert!(c.unregister_sse("dev", new_id).await);
        assert!(!c.send_sse_event("dev", "gone").await);
    }

    /// A replaced phone connection is told to close (its receiver ends), and its
    /// cleanup must not unregister the successor.
    #[tokio::test]
    async fn replaced_phone_closes_and_does_not_unregister_successor() {
        let c = Connections::new();
        let (old_id, mut old_rx) = c.register_phone("dev").await;
        let (new_id, mut new_rx) = c.register_phone("dev").await;
        assert!(old_rx.recv().await.is_none(), "old connection's channel closes when replaced");
        assert!(!c.unregister_phone("dev", old_id).await);
        assert!(c.send_to_phone("dev", "cmd").await);
        assert_eq!(new_rx.recv().await.as_deref(), Some("cmd"));
        assert!(c.evict_phone("dev").await);
        assert!(new_rx.recv().await.is_none(), "evicted connection's channel closes");
        assert!(!c.unregister_phone("dev", new_id).await);
        assert!(!c.is_phone_connected("dev").await);
    }

    #[tokio::test]
    async fn drain_signal_fires_within_spread() {
        let c = Connections::new();
        let sig = c.drain_signal("dev");
        assert!(!c.is_draining());
        c.start_drain(Duration::from_millis(50));
        assert!(c.is_draining());
        tokio::time::timeout(Duration::from_secs(1), sig).await.expect("drain signal fired");
    }

    #[tokio::test]
    async fn live_controllers_are_pruned_when_closed() {
        let c = Connections::new();
        let rx = c.register_controller("dev").await;
        assert!(c.has_live_controllers("dev").await);
        assert_eq!(c.counts().await.controllers, 1);
        drop(rx);
        assert!(!c.has_live_controllers("dev").await);
        assert_eq!(c.counts().await.controllers, 0);
    }
}
