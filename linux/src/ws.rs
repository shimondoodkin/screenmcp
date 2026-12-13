use futures_util::{SinkExt, StreamExt};
use serde_json::{json, Value};
use std::sync::atomic::{AtomicU32, Ordering};
use std::sync::Arc;
use std::time::Duration;
use tokio::sync::{mpsc, watch};
use tokio::time::{interval, Instant};
use tokio_tungstenite::tungstenite::Message;
use tracing::{error, info, warn};

const MAX_RECONNECT_ATTEMPTS: u32 = 10;

/// Close code the worker sends when a newer connection for the same device_id replaced
/// this one. Don't reconnect on it. (1012 means the worker is draining: do reconnect.)
const REPLACED_CLOSE_CODE: u16 = 4001;
pub const REPLACED_MESSAGE: &str =
    "Another ScreenMCP client connected with this device ID, so this one went offline. Click Connect to take over.";

use crate::commands;
use crate::config::Config;

/// Connection status shared with the tray.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ConnectionStatus {
    Disconnected,
    Connecting,
    Connected,
    Reconnecting,
    Error(String),
}

impl std::fmt::Display for ConnectionStatus {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Disconnected => write!(f, "Disconnected"),
            Self::Connecting => write!(f, "Connecting..."),
            Self::Connected => write!(f, "Connected"),
            Self::Reconnecting => write!(f, "Reconnecting..."),
            Self::Error(e) => write!(f, "Error: {e}"),
        }
    }
}

/// Commands from tray to WS manager.
#[derive(Debug)]
pub enum WsCommand {
    Connect,
    /// Connect directly to a specific worker URL (used by SSE events).
    ConnectToWorker(String),
    Disconnect,
    UpdateConfig(Config),
    Shutdown,
}

/// Discover a worker URL from the API server.
async fn discover_worker(api_url: &str, token: &str) -> Result<String, String> {
    let client = reqwest::Client::new();
    let resp = client
        .post(format!("{api_url}/api/discover"))
        .header("Authorization", format!("Bearer {token}"))
        .json(&serde_json::json!({}))
        .send()
        .await
        .map_err(|e| format!("discovery request failed: {e}"))?;

    if !resp.status().is_success() {
        let status = resp.status();
        let body = resp.text().await.unwrap_or_default();
        return Err(format!("discovery failed ({status}): {body}"));
    }

    let data: Value = resp
        .json()
        .await
        .map_err(|e| format!("discovery parse failed: {e}"))?;

    data.get("wsUrl")
        .and_then(|v| v.as_str())
        .map(|s| s.to_string())
        .ok_or_else(|| "discovery returned no wsUrl".to_string())
}

/// Convert an HTTP(S) URL to WS(S) if needed.
fn to_ws_url(url: &str) -> String {
    if url.starts_with("ws://") || url.starts_with("wss://") {
        return url.to_string();
    }
    if url.starts_with("https://") {
        return url.replacen("https://", "wss://", 1);
    }
    if url.starts_with("http://") {
        return url.replacen("http://", "ws://", 1);
    }
    format!("wss://{url}")
}

/// Run the WebSocket manager loop. This handles connect/disconnect/reconnect.
pub async fn run_ws_manager(
    mut cmd_rx: mpsc::Receiver<WsCommand>,
    status_tx: watch::Sender<ConnectionStatus>,
    initial_config: Config,
) {
    let config = Arc::new(tokio::sync::RwLock::new(initial_config.clone()));

    // Auto-connect on startup if configured (skip in opensource mode — SSE drives connections)
    let should_auto_connect = initial_config.auto_connect && initial_config.is_ready()
        && !initial_config.opensource_server_enabled;

    let (internal_tx, mut internal_rx) = mpsc::channel::<WsCommand>(16);

    if should_auto_connect {
        let _ = internal_tx.send(WsCommand::Connect).await;
    }

    let mut connection_task: Option<tokio::task::JoinHandle<()>> = None;
    let (disconnect_tx, _) = tokio::sync::broadcast::channel::<()>(1);
    let reconnect_attempts = Arc::new(AtomicU32::new(0));

    // SSE listener lifecycle (managed here so UpdateConfig can restart it)
    let mut sse_task: Option<tokio::task::JoinHandle<()>> = None;
    if initial_config.opensource_server_enabled && initial_config.is_ready() {
        let cfg = initial_config.clone();
        let sse_tx = internal_tx.clone();
        let (_, sse_shutdown_rx) = tokio::sync::broadcast::channel::<()>(1);
        sse_task = Some(tokio::spawn(async move {
            crate::sse::run_sse_listener(cfg, sse_tx, sse_shutdown_rx).await;
        }));
        info!("SSE listener started for opensource mode");
    }

    loop {
        let cmd = tokio::select! {
            Some(cmd) = cmd_rx.recv() => cmd,
            Some(cmd) = internal_rx.recv() => cmd,
            else => break,
        };

        match cmd {
            WsCommand::Connect => {
                // Cancel any existing connection
                if let Some(handle) = connection_task.take() {
                    handle.abort();
                }

                let attempts = reconnect_attempts.fetch_add(1, Ordering::SeqCst);
                if attempts >= MAX_RECONNECT_ATTEMPTS {
                    let _ = status_tx.send(ConnectionStatus::Error(
                        "max reconnect attempts reached".to_string(),
                    ));
                    warn!("max reconnect attempts ({MAX_RECONNECT_ATTEMPTS}) reached, giving up");
                    continue;
                }

                let cfg = config.read().await.clone();
                if !cfg.is_ready() {
                    let _ = status_tx.send(ConnectionStatus::Error(
                        "No token configured. Edit config file.".to_string(),
                    ));
                    info!("config not ready, config path: {}", Config::config_path().display());
                    continue;
                }

                let status_tx2 = status_tx.clone();
                let disconnect_rx = disconnect_tx.subscribe();
                let internal_tx2 = internal_tx.clone();
                let attempts_clone = reconnect_attempts.clone();

                connection_task = Some(tokio::spawn(async move {
                    run_connection(cfg, status_tx2, disconnect_rx, internal_tx2, None, attempts_clone).await;
                }));
            }
            WsCommand::ConnectToWorker(ws_url) => {
                // Cancel any existing connection
                if let Some(handle) = connection_task.take() {
                    handle.abort();
                }

                // Reset attempts for SSE-driven connections (SSE manages its own reconnect)
                reconnect_attempts.store(0, Ordering::SeqCst);

                let cfg = config.read().await.clone();
                if !cfg.is_ready() {
                    let _ = status_tx.send(ConnectionStatus::Error(
                        "No token configured.".to_string(),
                    ));
                    continue;
                }

                let status_tx2 = status_tx.clone();
                let disconnect_rx = disconnect_tx.subscribe();
                let internal_tx2 = internal_tx.clone();
                let attempts_clone = reconnect_attempts.clone();

                info!("connecting to worker from SSE event: {ws_url}");
                connection_task = Some(tokio::spawn(async move {
                    run_connection(cfg, status_tx2, disconnect_rx, internal_tx2, Some(ws_url), attempts_clone).await;
                }));
            }
            WsCommand::Disconnect => {
                let _ = disconnect_tx.send(());
                if let Some(handle) = connection_task.take() {
                    handle.abort();
                }
                reconnect_attempts.store(0, Ordering::SeqCst);
                let _ = status_tx.send(ConnectionStatus::Disconnected);
                info!("disconnected by user");
            }
            WsCommand::UpdateConfig(new_config) => {
                let old_config = config.read().await.clone();
                let oss_changed = old_config.opensource_server_enabled != new_config.opensource_server_enabled
                    || old_config.opensource_user_id != new_config.opensource_user_id
                    || old_config.opensource_api_url != new_config.opensource_api_url;

                *config.write().await = new_config.clone();

                // Restart SSE listener if settings changed
                if oss_changed {
                    if let Some(handle) = sse_task.take() {
                        handle.abort();
                        info!("stopped previous SSE listener");
                    }
                    if new_config.is_ready() {
                        let cfg = new_config.clone();
                        let sse_tx = internal_tx.clone();
                        let (_, sse_shutdown_rx) = tokio::sync::broadcast::channel::<()>(1);
                        sse_task = Some(tokio::spawn(async move {
                            crate::sse::run_sse_listener(cfg, sse_tx, sse_shutdown_rx).await;
                        }));
                        info!("started SSE listener");
                    }
                }

                info!("config updated");
            }
            WsCommand::Shutdown => {
                let _ = disconnect_tx.send(());
                if let Some(handle) = connection_task.take() {
                    handle.abort();
                }
                if let Some(handle) = sse_task.take() {
                    handle.abort();
                }
                break;
            }
        }
    }

    info!("ws manager shutting down");
}

/// Run a single connection attempt with auto-reconnect.
/// If `override_ws_url` is provided, skip discovery and connect directly.
/// SSE-driven connections (override_ws_url is Some) do NOT auto-reconnect.
async fn run_connection(
    config: Config,
    status_tx: watch::Sender<ConnectionStatus>,
    mut disconnect_rx: tokio::sync::broadcast::Receiver<()>,
    reconnect_tx: mpsc::Sender<WsCommand>,
    override_ws_url: Option<String>,
    reconnect_attempts: Arc<AtomicU32>,
) {
    let _ = status_tx.send(ConnectionStatus::Connecting);

    let is_sse_driven = override_ws_url.is_some();
    let token = config.effective_token().to_string();
    let api_url = config.effective_api_url().to_string();

    let attempt = reconnect_attempts.load(Ordering::SeqCst);
    let backoff_delay = std::cmp::min(1u64 << attempt, 30);

    // Discover worker URL
    let ws_url = if let Some(direct_url) = override_ws_url {
        to_ws_url(&direct_url)
    } else if let Some(ref direct_url) = config.worker_url {
        to_ws_url(direct_url)
    } else {
        match discover_worker(&api_url, &token).await {
            Ok(url) => to_ws_url(&url),
            Err(e) => {
                error!("worker discovery failed: {e}");
                let _ = status_tx.send(ConnectionStatus::Error(e));
                if !is_sse_driven {
                    schedule_reconnect(reconnect_tx, backoff_delay).await;
                }
                return;
            }
        }
    };

    info!("connecting to worker: {ws_url}");

    // Connect WebSocket
    let ws_stream = match tokio_tungstenite::connect_async(&ws_url).await {
        Ok((stream, _)) => stream,
        Err(e) => {
            error!("websocket connect failed: {e}");
            let _ = status_tx.send(ConnectionStatus::Error(format!("WS connect failed: {e}")));
            if !is_sse_driven {
                schedule_reconnect(reconnect_tx, backoff_delay).await;
            }
            return;
        }
    };

    let (mut ws_tx, mut ws_rx) = ws_stream.split();

    // Send auth message as a phone
    let auth_msg = json!({
        "type": "auth",
        "user_id": token,
        "role": "phone",
        "device_id": config.device_id,
        "last_ack": crate::replay::last_ack()
    });

    if let Err(e) = ws_tx
        .send(Message::Text(auth_msg.to_string().into()))
        .await
    {
        error!("failed to send auth: {e}");
        let _ = status_tx.send(ConnectionStatus::Error(format!("Auth send failed: {e}")));
        if !is_sse_driven {
            schedule_reconnect(reconnect_tx, backoff_delay).await;
        }
        return;
    }

    // Wait for auth_ok
    let auth_timeout = tokio::time::sleep(Duration::from_secs(10));
    tokio::pin!(auth_timeout);

    let auth_result = loop {
        tokio::select! {
            _ = &mut auth_timeout => {
                break Err("auth timeout".to_string());
            }
            msg = ws_rx.next() => {
                match msg {
                    Some(Ok(Message::Text(text))) => {
                        if let Ok(v) = serde_json::from_str::<Value>(&text.to_string()) {
                            match v.get("type").and_then(|t| t.as_str()) {
                                Some("auth_ok") => {
                                    let resume_from = v.get("resume_from").and_then(|r| r.as_i64()).unwrap_or(0);
                                    info!("authenticated, resume_from={resume_from}");
                                    break Ok(());
                                }
                                Some("auth_fail") => {
                                    let error = v.get("error").and_then(|e| e.as_str()).unwrap_or("unknown");
                                    break Err(format!("auth failed: {error}"));
                                }
                                _ => {}
                            }
                        }
                    }
                    Some(Ok(Message::Close(_))) | None => {
                        break Err("connection closed during auth".to_string());
                    }
                    _ => {}
                }
            }
            _ = disconnect_rx.recv() => {
                break Err("disconnected by user".to_string());
            }
        }
    };

    if let Err(e) = auth_result {
        error!("auth failed: {e}");
        let _ = status_tx.send(ConnectionStatus::Error(e));
        if !is_sse_driven {
            schedule_reconnect(reconnect_tx, backoff_delay).await;
        }
        return;
    }

    // Reset reconnect counter on successful auth
    reconnect_attempts.store(0, Ordering::SeqCst);
    let _ = status_tx.send(ConnectionStatus::Connected);
    info!("connected and authenticated as phone");

    // Main message loop
    let mut heartbeat_interval = interval(Duration::from_secs(30));
    let mut last_pong = Instant::now();
    let config = Arc::new(config);

    loop {
        tokio::select! {
            msg = ws_rx.next() => {
                match msg {
                    Some(Ok(Message::Text(text))) => {
                        let text_str = text.to_string();
                        if let Ok(v) = serde_json::from_str::<Value>(&text_str) {
                            // Check for ping
                            if v.get("type").and_then(|t| t.as_str()) == Some("ping") {
                                let pong = json!({"type": "pong"});
                                if let Err(e) = ws_tx.send(Message::Text(pong.to_string().into())).await {
                                    warn!("failed to send pong: {e}");
                                    break;
                                }
                                last_pong = Instant::now();
                                continue;
                            }

                            // Check for command (has id + cmd fields)
                            if let (Some(id), Some(cmd)) = (
                                v.get("id").and_then(|i| i.as_i64()),
                                v.get("cmd").and_then(|c| c.as_str()).map(|s| s.to_string()),
                            ) {
                                info!("received command id={id} cmd={cmd}");

                                // First send ack
                                let ack = json!({"ack": id});
                                if let Err(e) = ws_tx.send(Message::Text(ack.to_string().into())).await {
                                    warn!("failed to send ack: {e}");
                                    break;
                                }

                                // Don't run a replayed command twice; resend its earlier result.
                                let replay_key = crate::replay::key(id, &cmd, v.get("params"));
                                if let Some(cached) = crate::replay::cached_response(&replay_key) {
                                    info!("command id={id} cmd={cmd} already ran, resending its result");
                                    if let Err(e) = ws_tx.send(Message::Text(cached.to_string().into())).await {
                                        warn!("failed to send response: {e}");
                                        break;
                                    }
                                    continue;
                                }

                                // Execute command in a blocking thread (some commands do I/O)
                                let params = v.get("params").cloned();
                                let config_clone = config.clone();
                                let response = tokio::task::spawn_blocking(move || {
                                    commands::execute_command(
                                        id,
                                        &cmd,
                                        params.as_ref(),
                                        &config_clone,
                                    )
                                })
                                .await
                                .unwrap_or_else(|e| {
                                    json!({
                                        "id": id,
                                        "status": "error",
                                        "error": format!("command panicked: {e}")
                                    })
                                });

                                crate::replay::record(id, replay_key, &response);
                                let resp_str = response.to_string();
                                if let Err(e) = ws_tx.send(Message::Text(resp_str.into())).await {
                                    warn!("failed to send response: {e}");
                                    break;
                                }
                                info!("sent response for command id={id}");
                            }
                        }
                    }
                    Some(Ok(Message::Ping(data))) => {
                        let _ = ws_tx.send(Message::Pong(data)).await;
                        last_pong = Instant::now();
                    }
                    Some(Ok(Message::Close(frame))) => {
                        if frame.as_ref().map(|f| u16::from(f.code)) == Some(REPLACED_CLOSE_CODE) {
                            // A newer connection for this device_id took over. Reconnecting
                            // would take it back and the two would fight forever.
                            warn!("replaced by another connection for this device; not reconnecting");
                            let _ = status_tx.send(ConnectionStatus::Error(REPLACED_MESSAGE.to_string()));
                            return;
                        }
                        // Anything else, including 1012 (worker draining): reconnect below.
                        info!("websocket closed by server: {:?}", frame.as_ref().map(|f| f.code));
                        break;
                    }
                    None => {
                        info!("websocket closed by server");
                        break;
                    }
                    Some(Err(e)) => {
                        warn!("websocket error: {e}");
                        break;
                    }
                    _ => {}
                }
            }
            _ = heartbeat_interval.tick() => {
                if last_pong.elapsed() > Duration::from_secs(90) {
                    warn!("no pong received in 90s, disconnecting");
                    break;
                }
            }
            _ = disconnect_rx.recv() => {
                info!("disconnect requested");
                let _ = ws_tx.close().await;
                return; // Don't reconnect
            }
        }
    }

    // Connection lost
    if is_sse_driven {
        // SSE will send a new ConnectToWorker event
        let _ = status_tx.send(ConnectionStatus::Disconnected);
    } else {
        let attempt = reconnect_attempts.load(Ordering::SeqCst);
        let backoff_delay = std::cmp::min(1u64 << attempt, 30);
        let _ = status_tx.send(ConnectionStatus::Reconnecting);
        schedule_reconnect(reconnect_tx, backoff_delay).await;
    }
}

async fn schedule_reconnect(tx: mpsc::Sender<WsCommand>, delay_secs: u64) {
    tokio::spawn(async move {
        tokio::time::sleep(Duration::from_secs(delay_secs)).await;
        let _ = tx.send(WsCommand::Connect).await;
    });
}
