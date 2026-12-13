pub mod connections;
pub mod protocol;
pub mod ws;
pub mod file_auth;
pub mod file_state;
pub mod ip_whitelist;

use async_trait::async_trait;

use crate::protocol::Command;

pub type BackendError = Box<dyn std::error::Error + Send + Sync>;

// ---------------------------------------------------------------------------
// IP tracking backend — extensible trait for recording connection IPs
// ---------------------------------------------------------------------------

/// Pluggable IP tracking. The open-source worker ships with `NoopIpTracking`;
/// the cloud worker overrides with real IP recording.
#[async_trait]
pub trait IpTrackingBackend: Send + Sync + 'static {
    /// Record a connection IP after successful auth.
    async fn record_ip(
        &self,
        _firebase_uid: &str,
        _device_id: &str,
        _ip_address: &str,
        _role: &str,
    ) {}
}

/// No-op IP tracking backend — never records.
pub struct NoopIpTracking;

#[async_trait]
impl IpTrackingBackend for NoopIpTracking {}

// ---------------------------------------------------------------------------
// Usage backend — extensible trait for command-level usage tracking
// ---------------------------------------------------------------------------

/// Result of a usage check.
#[derive(Debug, Clone)]
pub enum UsageCheck {
    Allowed,
    LimitReached { current: i64, limit: i64 },
}

/// Pluggable usage tracking.  The open-source worker ships with `NoopUsage`;
/// the cloud worker overrides with real limit checking + logging.
#[async_trait]
pub trait UsageBackend: Send + Sync + 'static {
    /// Check whether the command is allowed and, if so, record it.
    async fn check_and_record(
        &self,
        api_key: &str,
        firebase_uid: &str,
        command: &str,
        device_id: Option<&str>,
    ) -> UsageCheck;

    /// Flush any buffered usage data for the given API key (e.g. on disconnect).
    async fn flush_key(&self, _api_key: &str) {}
}

/// No-op usage backend — always allows, never records.
pub struct NoopUsage;

#[async_trait]
impl UsageBackend for NoopUsage {
    async fn check_and_record(
        &self,
        _api_key: &str,
        _firebase_uid: &str,
        _command: &str,
        _device_id: Option<&str>,
    ) -> UsageCheck {
        UsageCheck::Allowed
    }
}

/// Result from token verification, includes user ID and optional IP whitelist.
#[derive(Debug, Clone)]
pub struct VerifyResult {
    pub firebase_uid: String,
    /// IP whitelist text (one IP/CIDR per line). Empty = whitelist disabled.
    pub ip_whitelist: String,
}

#[async_trait]
pub trait AuthBackend: Send + Sync + 'static {
    /// Verify a token/API key, returning user info on success.
    async fn verify_token(&self, token: &str) -> Result<VerifyResult, String>;

    /// Check if a device_id is allowed to connect.
    /// API backend always returns Ok. File backend checks against allowed list.
    async fn verify_device(&self, device_id: &str) -> Result<(), String> {
        let _ = device_id;
        Ok(())
    }

    /// Called on worker startup (e.g. register with API server).
    async fn on_startup(&self) -> Result<(), String> {
        Ok(())
    }

    /// Called on worker shutdown (e.g. unregister from API server).
    async fn on_shutdown(&self) -> Result<(), String> {
        Ok(())
    }

    /// Shared secret for POST /notify authentication.
    /// If None, /notify is unauthenticated (backwards compat / dev).
    fn notify_secret(&self) -> Option<&str> {
        None
    }
}

#[async_trait]
pub trait StateBackend: Send + Sync + 'static {
    async fn register_connection(&self, device_id: &str) -> Result<(), BackendError>;
    async fn unregister_connection(&self, device_id: &str) -> Result<(), BackendError>;
    async fn get_last_ack(&self, device_id: &str) -> Result<i64, BackendError>;
    async fn process_ack(&self, device_id: &str, ack_id: i64) -> Result<(), BackendError>;
    async fn get_pending_commands(
        &self,
        device_id: &str,
        since_ack: i64,
    ) -> Result<Vec<Command>, BackendError>;
    async fn enqueue_command(
        &self,
        device_id: &str,
        cmd: String,
        params: Option<serde_json::Value>,
    ) -> Result<Command, BackendError>;
    async fn store_response(
        &self,
        device_id: &str,
        cmd_id: i64,
        response_json: &str,
    ) -> Result<(), BackendError>;

    /// Record that a device is reachable on this worker over `channel`
    /// ("ws" for a phone WebSocket, "sse" for an event stream). Called on
    /// connect and again on every heartbeat, so a backend can store it with a
    /// short expiry and stale entries vanish if the worker dies.
    async fn set_presence(&self, _device_id: &str, _channel: &str) -> Result<(), BackendError> {
        Ok(())
    }

    /// Clear presence recorded by `set_presence` when the channel closes.
    async fn clear_presence(&self, _device_id: &str, _channel: &str) -> Result<(), BackendError> {
        Ok(())
    }

    // -- Cluster: several workers behind one load balancer --------------------
    //
    // A phone and the controller driving it may land on different workers.
    // These hooks let a worker reach the worker that holds the other side.
    // The single-worker default does nothing, and every hook is best effort:
    // commands also sit in the pending queue and are replayed on reconnect.

    /// True if the phone has a WebSocket open on another worker.
    async fn phone_connected_elsewhere(&self, _device_id: &str) -> bool {
        false
    }

    /// Deliver a command (JSON) to the phone if another worker holds it.
    /// Returns true if that worker accepted it for its phone.
    async fn forward_to_phone(&self, _device_id: &str, _message: &str) -> bool {
        false
    }

    /// Deliver a phone message to controllers watching `device_id` on other
    /// workers: a command response (`cmd_id` set) or an event (`cmd_id` None).
    async fn forward_to_controllers(&self, _device_id: &str, _cmd_id: Option<i64>, _message: &str) {}

    /// Deliver an SSE event to the device if another worker holds its stream.
    async fn forward_sse(&self, _device_id: &str, _event: &str) -> bool {
        false
    }

    /// The device is connecting `channel` ("ws" or "sse") here: close any such
    /// connection it still has on another worker.
    async fn evict_elsewhere(&self, _device_id: &str, _channel: &str) {}

    /// Record that a controller on this worker watches `device_id`, so the
    /// phone's worker forwards responses here. Refreshed on every heartbeat.
    async fn watch_device(&self, _device_id: &str) {}

    /// Called when the last controller on this worker for `device_id` leaves.
    async fn unwatch_device(&self, _device_id: &str) {}
}
