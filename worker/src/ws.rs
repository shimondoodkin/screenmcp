use std::net::SocketAddr;
use std::sync::Arc;
use std::time::Duration;

use futures_util::{SinkExt, StreamExt};
use tokio::net::TcpStream;
use tokio::time::{interval, timeout};
use tokio_tungstenite::tungstenite::Message;
use tracing::{error, info, warn};

use crate::{AuthBackend, IpTrackingBackend, StateBackend, UsageBackend, UsageCheck};
use crate::connections::Connections;
use crate::ip_whitelist::IpWhitelist;
use crate::protocol::{
    check_version_compatible, parse_controller_message, parse_phone_message,
    version_error, PhoneMessage, ServerMessage,
};

use std::collections::HashMap;

const HEARTBEAT_INTERVAL: Duration = Duration::from_secs(30);
const HEARTBEAT_TIMEOUT: Duration = Duration::from_secs(60);
const AUTH_TIMEOUT: Duration = Duration::from_secs(10);

/// Parsed HTTP request fields.
struct HttpRequest {
    method: String,
    path: String,
    query: HashMap<String, String>,
    headers: HashMap<String, String>,
    body: String,
}

/// Parse a raw HTTP request into method, path, query params, headers, and body.
fn parse_http_request(raw: &str) -> HttpRequest {
    let mut method = String::new();
    let mut path = String::new();
    let mut query = HashMap::new();
    let mut headers = HashMap::new();

    // Split headers from body
    let (header_section, body_section) = if let Some(idx) = raw.find("\r\n\r\n") {
        (&raw[..idx], &raw[idx + 4..])
    } else if let Some(idx) = raw.find("\n\n") {
        (&raw[..idx], &raw[idx + 2..])
    } else {
        (raw, "")
    };
    let body = body_section.to_string();

    let mut lines = header_section.lines();

    // Request line: METHOD /path?query HTTP/1.1
    if let Some(request_line) = lines.next() {
        let parts: Vec<&str> = request_line.split_whitespace().collect();
        if parts.len() >= 2 {
            method = parts[0].to_string();
            let full_path = parts[1];
            if let Some(qmark) = full_path.find('?') {
                path = full_path[..qmark].to_string();
                let query_str = &full_path[qmark + 1..];
                for pair in query_str.split('&') {
                    if let Some(eq) = pair.find('=') {
                        query.insert(pair[..eq].to_string(), pair[eq + 1..].to_string());
                    }
                }
            } else {
                path = full_path.to_string();
            }
        }
    }

    // Headers
    for line in lines {
        if let Some(colon) = line.find(':') {
            let key = line[..colon].trim().to_lowercase();
            let value = line[colon + 1..].trim().to_string();
            headers.insert(key, value);
        }
    }

    HttpRequest { method, path, query, headers, body }
}

/// Extract the real client IP from X-Forwarded-For header, falling back to the peer address.
fn extract_client_ip(headers: &HashMap<String, String>, peer_addr: &SocketAddr) -> String {
    if let Some(xff) = headers.get("x-forwarded-for") {
        // X-Forwarded-For: client, proxy1, proxy2 — take the first (original client)
        if let Some(first) = xff.split(',').next() {
            let trimmed = first.trim();
            if !trimmed.is_empty() {
                return trimmed.to_string();
            }
        }
    }
    peer_addr.ip().to_string()
}

/// Largest HTTP request body accepted (a forwarded response with a big screenshot).
const MAX_HTTP_BODY: usize = 64 * 1024 * 1024;

/// Read an HTTP request: up to the end of the headers, then Content-Length body bytes.
async fn read_http_request(reader: &mut tokio::net::tcp::OwnedReadHalf) -> String {
    use tokio::io::AsyncReadExt;
    let mut buf: Vec<u8> = Vec::with_capacity(8192);
    let mut chunk = vec![0u8; 65536];
    let mut header_end: Option<usize> = None;
    let mut content_length = 0usize;
    loop {
        if let Some(end) = header_end {
            if buf.len() >= end + content_length {
                break;
            }
        }
        let n = match timeout(Duration::from_secs(30), reader.read(&mut chunk)).await {
            Ok(Ok(n)) if n > 0 => n,
            _ => break,
        };
        buf.extend_from_slice(&chunk[..n]);
        if header_end.is_none() {
            if let Some(pos) = find_subslice(&buf, b"\r\n\r\n") {
                header_end = Some(pos + 4);
                let head = String::from_utf8_lossy(&buf[..pos]).to_lowercase();
                content_length = head
                    .lines()
                    .find_map(|l| l.strip_prefix("content-length:"))
                    .and_then(|v| v.trim().parse().ok())
                    .unwrap_or(0)
                    .min(MAX_HTTP_BODY);
            } else if buf.len() > 64 * 1024 {
                break; // headers too large
            }
        }
    }
    String::from_utf8_lossy(&buf).into_owned()
}

fn find_subslice(haystack: &[u8], needle: &[u8]) -> Option<usize> {
    haystack.windows(needle.len()).position(|w| w == needle)
}

/// Write a JSON HTTP response and close the connection.
async fn write_json(writer: &mut tokio::net::tcp::OwnedWriteHalf, status: &str, body: &str) {
    use tokio::io::AsyncWriteExt;
    let resp = format!(
        "HTTP/1.1 {status}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
        body.len()
    );
    let _ = writer.write_all(resp.as_bytes()).await;
    let _ = writer.shutdown().await;
}

/// Worker-to-worker and operator endpoints under /internal/.
///
/// Authenticated with the notify secret as a Bearer token. Requests that came
/// through the load balancer (they carry X-Forwarded-For) are refused, so these
/// are reachable only on the internal network. Without a configured secret,
/// only loopback callers are accepted (open-source single worker).
///
///   POST /internal/phone       {device_id, message}          -> deliver to local phone
///   POST /internal/controllers {device_id, message, cmd_id?} -> deliver to local controllers
///   POST /internal/sse         {device_id, event}            -> deliver to local SSE stream
///   POST /internal/evict       {device_id, channel: ws|sse}  -> close local phone/SSE
///   POST /internal/drain       {spread_secs?}                -> start a drain
///   GET  /internal/stats                                     -> connection counts
async fn handle_internal(
    method: &str,
    path: &str,
    req: &HttpRequest,
    addr: SocketAddr,
    connections: &Arc<Connections>,
    auth: &Arc<dyn AuthBackend>,
) -> (&'static str, String) {
    if req.headers.contains_key("x-forwarded-for") {
        return ("404 Not Found", r#"{"error":"not found"}"#.into());
    }
    let bearer = req
        .headers
        .get("authorization")
        .and_then(|v| v.strip_prefix("Bearer ").or_else(|| v.strip_prefix("bearer ")));
    let authorized = match auth.notify_secret() {
        Some(secret) => bearer == Some(secret),
        None => addr.ip().is_loopback(),
    };
    if !authorized {
        warn!(%addr, path, "internal request rejected");
        return ("401 Unauthorized", r#"{"error":"unauthorized"}"#.into());
    }

    let body: serde_json::Value = if req.body.trim().is_empty() {
        serde_json::json!({})
    } else {
        match serde_json::from_str(&req.body) {
            Ok(v) => v,
            Err(_) => return ("400 Bad Request", r#"{"error":"invalid JSON body"}"#.into()),
        }
    };
    let device_id = body.get("device_id").and_then(|v| v.as_str()).map(|s| s.replace('-', ""));
    let text = |k: &str| body.get(k).and_then(|v| v.as_str()).map(str::to_string);
    let missing = || ("400 Bad Request", r#"{"error":"missing device_id or message"}"#.to_string());

    match (method, path) {
        ("POST", "/internal/phone") => {
            let (Some(device_id), Some(message)) = (device_id, text("message")) else { return missing() };
            let delivered = connections.send_to_phone(&device_id, &message).await;
            ("200 OK", serde_json::json!({ "delivered": delivered }).to_string())
        }
        ("POST", "/internal/controllers") => {
            let (Some(device_id), Some(message)) = (device_id, text("message")) else { return missing() };
            match body.get("cmd_id").and_then(|v| v.as_i64()) {
                Some(cmd_id) => connections.notify_response(&device_id, cmd_id, &message),
                None => connections.send_to_controllers(&device_id, &message).await,
            }
            ("200 OK", r#"{"ok":true}"#.into())
        }
        ("POST", "/internal/sse") => {
            let (Some(device_id), Some(event)) = (device_id, text("event")) else { return missing() };
            let delivered = connections.send_sse_event(&device_id, &event).await;
            ("200 OK", serde_json::json!({ "delivered": delivered }).to_string())
        }
        ("POST", "/internal/evict") => {
            let Some(device_id) = device_id else { return missing() };
            let evicted = match text("channel").as_deref() {
                Some("sse") => connections.evict_sse(&device_id).await,
                _ => connections.evict_phone(&device_id).await,
            };
            ("200 OK", serde_json::json!({ "evicted": evicted }).to_string())
        }
        ("POST", "/internal/drain") => {
            let spread = body.get("spread_secs").and_then(|v| v.as_u64()).unwrap_or(60);
            connections.start_drain(Duration::from_secs(spread));
            let counts = connections.counts().await;
            ("200 OK", serde_json::json!({ "draining": true, "spread_secs": spread, "counts": counts }).to_string())
        }
        ("GET", "/internal/stats") => {
            let counts = connections.counts().await;
            ("200 OK", serde_json::json!({ "draining": connections.is_draining(), "counts": counts }).to_string())
        }
        _ => ("404 Not Found", r#"{"error":"not found"}"#.into()),
    }
}

/// WebSocket close code for a connection replaced by a newer one for the same
/// device_id (here or on another worker). Clients must NOT reconnect on it:
/// another instance with the same device id is now connected, and reconnecting
/// would knock that one off in turn.
pub const CLOSE_REPLACED: u16 = 4001;

fn replaced_close_frame() -> Message {
    use tokio_tungstenite::tungstenite::protocol::CloseFrame;
    Message::Close(Some(CloseFrame {
        code: CLOSE_REPLACED.into(),
        reason: "replaced: another connection for this device_id".into(),
    }))
}

/// Close frame sent to clients when the worker drains: 1012 "service restart",
/// which tells them to reconnect.
fn drain_close_frame() -> Message {
    use tokio_tungstenite::tungstenite::protocol::frame::coding::CloseCode;
    use tokio_tungstenite::tungstenite::protocol::CloseFrame;
    Message::Close(Some(CloseFrame { code: CloseCode::Restart, reason: "worker draining, reconnect".into() }))
}

/// Handle a new connection: if it's a WebSocket upgrade, proceed; otherwise return HTTP 200.
pub async fn handle_connection(
    stream: TcpStream,
    addr: SocketAddr,
    state: Arc<dyn StateBackend>,
    connections: Arc<Connections>,
    auth: Arc<dyn AuthBackend>,
    usage: Arc<dyn UsageBackend>,
    ip_tracking: Arc<dyn IpTrackingBackend>,
) {
    // Peek at the first bytes to check if this is a WebSocket upgrade
    let mut buf = [0u8; 2048];
    let n = match stream.peek(&mut buf).await {
        Ok(n) => n,
        Err(e) => {
            error!(%addr, "peek failed: {e}");
            return;
        }
    };

    let request_str = String::from_utf8_lossy(&buf[..n]);
    let peeked_headers = parse_http_request(&request_str);
    let is_websocket = request_str
        .lines()
        .any(|line| line.to_lowercase().starts_with("upgrade:") && line.to_lowercase().contains("websocket"));

    // Extract real client IP from X-Forwarded-For (set by load balancer)
    let client_ip = extract_client_ip(&peeked_headers.headers, &addr);

    if !is_websocket {
        // Plain HTTP request — parse and route
        use tokio::io::AsyncWriteExt;
        let (mut reader, mut writer) = stream.into_split();

        // Read the whole request: headers, then Content-Length bytes of body.
        // Forwarded command responses carry screenshots, far bigger than one read.
        let raw = read_http_request(&mut reader).await;
        let parsed = parse_http_request(&raw);

        match (parsed.method.as_str(), parsed.path.as_str()) {
            ("GET", "/events") => {
                handle_sse(writer, addr, &parsed, connections, auth, state.clone()).await;
            }
            ("POST", "/notify") => {
                handle_notify(writer, addr, &parsed.body, &parsed.headers, connections, auth, state.clone()).await;
            }
            (method, path) if path.starts_with("/internal/") => {
                let (status, body) = handle_internal(method, path, &parsed, addr, &connections, &auth).await;
                write_json(&mut writer, status, &body).await;
            }
            ("OPTIONS", "/events") | ("OPTIONS", "/notify") => {
                let response = "HTTP/1.1 204 No Content\r\n\
                    Access-Control-Allow-Origin: *\r\n\
                    Access-Control-Allow-Methods: GET, POST, OPTIONS\r\n\
                    Access-Control-Allow-Headers: Authorization, Content-Type\r\n\
                    Content-Length: 0\r\n\
                    Connection: close\r\n\r\n";
                let _ = writer.write_all(response.as_bytes()).await;
                let _ = writer.shutdown().await;
            }
            _ => {
                let body = r#"{"status":"ok"}"#;
                let response = format!(
                    "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                    body.len(),
                    body
                );
                let _ = writer.write_all(response.as_bytes()).await;
                let _ = writer.shutdown().await;
            }
        }
        return;
    }

    let ws_stream = match tokio_tungstenite::accept_async(stream).await {
        Ok(ws) => ws,
        Err(e) => {
            error!(%addr, "websocket handshake failed: {e}");
            return;
        }
    };

    info!(%addr, "new connection");

    let (mut ws_tx, mut ws_rx) = ws_stream.split();

    // Wait for auth message with timeout
    let auth_result = timeout(AUTH_TIMEOUT, async {
        while let Some(msg) = ws_rx.next().await {
            match msg {
                Ok(Message::Text(text)) => match parse_phone_message(&text) {
                    Ok(PhoneMessage::Auth(auth)) if auth.msg_type == "auth" => {
                        return Some(auth);
                    }
                    _ => {
                        let err = ServerMessage::error("expected auth message");
                        let json = serde_json::to_string(&err).unwrap();
                        let _ = ws_tx.send(Message::Text(json.into())).await;
                    }
                },
                Ok(Message::Close(_)) => return None,
                Err(e) => {
                    warn!(%addr, "error during auth: {e}");
                    return None;
                }
                _ => {}
            }
        }
        None
    })
    .await;

    let auth_msg = match auth_result {
        Ok(Some(auth_msg)) => auth_msg,
        _ => {
            warn!(%addr, "auth timeout or failed");
            let err = ServerMessage::auth_fail("auth timeout");
            let json = serde_json::to_string(&err).unwrap();
            let _ = ws_tx.send(Message::Text(json.into())).await;
            let _ = ws_tx.close().await;
            return;
        }
    };

    // Extract token from role-specific field: phones send user_id, controllers send key
    let token = match auth_msg.role.as_str() {
        "controller" => auth_msg.key.clone(),
        _ => auth_msg.user_id.clone(),
    };
    let token = match token {
        Some(t) if !t.is_empty() => t,
        _ => {
            warn!(%addr, "missing auth credential");
            let err = ServerMessage::auth_fail("missing auth credential");
            let json = serde_json::to_string(&err).unwrap();
            let _ = ws_tx.send(Message::Text(json.into())).await;
            let _ = ws_tx.close().await;
            return;
        }
    };

    // Verify token via auth backend
    let verify_result = match auth.verify_token(&token).await {
        Ok(r) => r,
        Err(e) => {
            warn!(%addr, "auth verification failed: {e}");
            let err = ServerMessage::auth_fail("invalid token");
            let json = serde_json::to_string(&err).unwrap();
            let _ = ws_tx.send(Message::Text(json.into())).await;
            let _ = ws_tx.close().await;
            return;
        }
    };
    let firebase_uid = verify_result.firebase_uid;
    let role = auth_msg.role.clone();

    // Use client-provided device_id for routing (required for phones, optional for controllers)
    let device_id = match auth_msg.device_id {
        Some(ref id) if !id.is_empty() => id.replace('-', ""),
        _ => firebase_uid.clone(), // fallback for backwards compat
    };

    // Verify device is allowed (file backend checks against config)
    if let Err(e) = auth.verify_device(&device_id).await {
        warn!(%addr, %device_id, "device verification failed: {e}");
        let err = ServerMessage::auth_fail("device not allowed");
        let json = serde_json::to_string(&err).unwrap();
        let _ = ws_tx.send(Message::Text(json.into())).await;
        let _ = ws_tx.close().await;
        return;
    }

    info!(%addr, %firebase_uid, %device_id, %role, %client_ip, "authenticated");

    // Check IP whitelist (uses whitelist from verify response — no extra API call)
    let whitelist = IpWhitelist::from_text(&verify_result.ip_whitelist);
    if let Err(e) = whitelist.check(&client_ip) {
        warn!(%addr, %firebase_uid, %client_ip, "IP blocked by whitelist: {e}");
        let err = ServerMessage::auth_fail("connection from this IP is not allowed");
        let json = serde_json::to_string(&err).unwrap();
        let _ = ws_tx.send(Message::Text(json.into())).await;
        let _ = ws_tx.close().await;
        return;
    }

    // Record connection IP (fire-and-forget in background)
    {
        let ip_tracking = Arc::clone(&ip_tracking);
        let firebase_uid_owned = firebase_uid.clone();
        let device_id_owned = device_id.clone();
        let role_owned = role.clone();
        let client_ip_owned = client_ip.clone();
        tokio::spawn(async move {
            ip_tracking.record_ip(&firebase_uid_owned, &device_id_owned, &client_ip_owned, &role_owned).await;
        });
    }

    // Check client version compatibility if version info was provided
    if let Some(ref version) = auth_msg.version {
        info!(%addr, %device_id, %version, "client version reported");
        if let Err(msg) = check_version_compatible(version) {
            warn!(%addr, %device_id, %version, "version incompatible: {msg}");
            let err = ServerMessage::version_error(version_error::OUTDATED_CLIENT, &msg);
            let json = serde_json::to_string(&err).unwrap();
            let _ = ws_tx.send(Message::Text(json.into())).await;
            let _ = ws_tx.close().await;
            return;
        }
        // Store version in connections registry
        connections.set_version(&device_id, version.clone()).await;
    }

    match role.as_str() {
        "controller" => {
            let target_device_id = auth_msg.target_device_id.map(|id| id.replace('-', "")).unwrap_or_else(|| device_id.clone());
            handle_controller_connection(ws_tx, ws_rx, addr, &device_id, &target_device_id, &token, &firebase_uid, state, connections, usage)
                .await;
        }
        _ => {
            // Default: phone
            handle_phone_connection(
                ws_tx,
                ws_rx,
                addr,
                &device_id,
                auth_msg.last_ack,
                state,
                connections,
            )
            .await;
        }
    }
}

/// Handle a phone connection: register, replay commands, relay responses.
async fn handle_phone_connection(
    mut ws_tx: futures_util::stream::SplitSink<
        tokio_tungstenite::WebSocketStream<TcpStream>,
        Message,
    >,
    mut ws_rx: futures_util::stream::SplitStream<tokio_tungstenite::WebSocketStream<TcpStream>>,
    addr: SocketAddr,
    device_id: &str,
    last_ack: i64,
    state: Arc<dyn StateBackend>,
    connections: Arc<Connections>,
) {
    // Register in Connections (in-memory) — replaces any existing connection for this device_id
    // Close any connection this device still has on another worker, so commands
    // have exactly one place to go.
    state.evict_elsewhere(device_id, "ws").await;
    let (phone_reg, mut cmd_rx) = connections.register_phone(device_id).await;

    // Register in state backend
    if let Err(e) = state.register_connection(device_id).await {
        error!(device_id, "failed to register connection: {e}");
    }
    if let Err(e) = state.set_presence(device_id, "ws").await {
        warn!(device_id, "failed to set ws presence: {e}");
    }
    state
        .forward_to_controllers(device_id, None, &crate::connections::phone_status_event("phone_status", true))
        .await;

    // Send auth_ok
    let server_ack = state.get_last_ack(device_id).await.unwrap_or(0);
    let resume_from = last_ack.max(server_ack);
    let auth_ok = ServerMessage::auth_ok(resume_from);
    let json = serde_json::to_string(&auth_ok).unwrap();
    if ws_tx.send(Message::Text(json.into())).await.is_err() {
        connections.unregister_phone(device_id, phone_reg).await;
        return;
    }

    // Replay pending commands the device hasn't acknowledged. Use the higher of
    // the client's and the server's ack, so a client that always reports
    // last_ack 0 isn't sent commands it already answered.
    match state.get_pending_commands(device_id, resume_from).await {
        Ok(commands) => {
            for cmd in commands {
                let json = serde_json::to_string(&cmd).unwrap();
                if ws_tx.send(Message::Text(json.into())).await.is_err() {
                    error!(device_id, "failed to replay command");
                    connections.unregister_phone(device_id, phone_reg).await;
                    return;
                }
            }
        }
        Err(e) => {
            warn!(device_id, "failed to get pending commands: {e}");
        }
    }

    // Main connection loop
    let mut heartbeat = interval(HEARTBEAT_INTERVAL);
    let mut last_pong = tokio::time::Instant::now();
    let drain = connections.drain_signal(device_id);
    tokio::pin!(drain);

    loop {
        tokio::select! {
            // Worker is draining: close so the phone reconnects to another worker
            _ = &mut drain => {
                info!(device_id, "draining: closing phone connection");
                let _ = ws_tx.send(drain_close_frame()).await;
                break;
            }

            // Incoming message from phone
            msg = ws_rx.next() => {
                match msg {
                    Some(Ok(Message::Text(text))) => {
                        match parse_phone_message(&text) {
                            Ok(PhoneMessage::Ack(ack)) => {
                                if let Err(e) = state.process_ack(device_id, ack.ack).await {
                                    warn!(device_id, "failed to process ack: {e}");
                                }
                            }
                            Ok(PhoneMessage::Response(resp)) => {
                                info!(device_id, id = resp.id, status = %resp.status, "command response");
                                let resp_json = serde_json::to_string(&resp).unwrap_or_default();
                                // Store in state backend
                                if let Err(e) = state.store_response(device_id, resp.id, &resp_json).await {
                                    warn!(device_id, "failed to store response: {e}");
                                }
                                // Notify controllers via broadcast, and on other workers
                                connections.notify_response(device_id, resp.id, &resp_json);
                                state.forward_to_controllers(device_id, Some(resp.id), &resp_json).await;
                                // Also process as an ack
                                if let Err(e) = state.process_ack(device_id, resp.id).await {
                                    warn!(device_id, "failed to process response ack: {e}");
                                }
                            }
                            Ok(PhoneMessage::Pong(_)) => {
                                last_pong = tokio::time::Instant::now();
                            }
                            Ok(PhoneMessage::Auth(_)) => {
                                warn!(device_id, "unexpected auth message after authentication");
                            }
                            Err(e) => {
                                warn!(device_id, "failed to parse message: {e}");
                            }
                        }
                    }
                    Some(Ok(Message::Pong(_))) => {
                        last_pong = tokio::time::Instant::now();
                    }
                    Some(Ok(Message::Close(_))) | None => {
                        info!(device_id, "phone connection closed");
                        break;
                    }
                    Some(Err(e)) => {
                        warn!(device_id, "websocket error: {e}");
                        break;
                    }
                    _ => {}
                }
            }

            // External command to send to phone (from controllers via Connections)
            cmd = cmd_rx.recv() => {
                match cmd {
                    Some(cmd_json) => {
                        if ws_tx.send(Message::Text(cmd_json.into())).await.is_err() {
                            error!(device_id, "failed to send command to phone");
                            break;
                        }
                    }
                    None => {
                        // A newer connection for this device replaced or evicted us
                        info!(device_id, "phone connection superseded, closing");
                        let _ = ws_tx.send(replaced_close_frame()).await;
                        break;
                    }
                }
            }

            // Heartbeat tick
            _ = heartbeat.tick() => {
                if last_pong.elapsed() > HEARTBEAT_TIMEOUT {
                    warn!(device_id, "heartbeat timeout, disconnecting phone");
                    break;
                }
                let ping = ServerMessage::ping();
                let json = serde_json::to_string(&ping).unwrap();
                if ws_tx.send(Message::Text(json.into())).await.is_err() {
                    break;
                }
                let _ = state.set_presence(device_id, "ws").await;
            }
        }
    }

    // Cleanup. A superseded connection leaves registry, presence and version
    // to its successor.
    if connections.unregister_phone(device_id, phone_reg).await {
        let _ = state.clear_presence(device_id, "ws").await;
        connections.remove_version(device_id).await;
        if let Err(e) = state.unregister_connection(device_id).await {
            error!(device_id, "failed to unregister: {e}");
        }
        // Tell remote controllers, unless the phone already reconnected elsewhere
        if !state.phone_connected_elsewhere(device_id).await {
            state
                .forward_to_controllers(device_id, None, &crate::connections::phone_status_event("phone_status", false))
                .await;
        }
    }
    let _ = ws_tx.close().await;
    info!(%addr, device_id, "phone disconnected");
}

/// Handle a controller connection: auth with phone status, relay commands, stream responses.
async fn handle_controller_connection(
    mut ws_tx: futures_util::stream::SplitSink<
        tokio_tungstenite::WebSocketStream<TcpStream>,
        Message,
    >,
    mut ws_rx: futures_util::stream::SplitStream<tokio_tungstenite::WebSocketStream<TcpStream>>,
    addr: SocketAddr,
    device_id: &str,
    target_device_id: &str,
    api_key: &str,
    firebase_uid: &str,
    state: Arc<dyn StateBackend>,
    connections: Arc<Connections>,
    usage: Arc<dyn UsageBackend>,
) {
    // Check if phone is connected, here or on another worker
    let phone_here = connections.is_phone_connected(target_device_id).await;
    let phone_connected = phone_here || state.phone_connected_elsewhere(target_device_id).await;

    // Check cross-version compatibility between controller and target phone
    // (versions are only known for phones on this worker)
    if phone_here {
        if let Some(phone_version) = connections.get_version(target_device_id).await {
            if let Err(msg) = check_version_compatible(&phone_version) {
                // The phone on the other end is outdated
                let controller_version = connections.get_version(device_id).await;
                let controller_ok = controller_version
                    .as_ref()
                    .map(|v| check_version_compatible(v).is_ok())
                    .unwrap_or(true);

                let (code, error_msg) = if !controller_ok {
                    (version_error::BOTH_OUTDATED, format!(
                        "Both your client and the target device ({}) are outdated. Please update both.",
                        phone_version
                    ))
                } else {
                    (version_error::OUTDATED_REMOTE, format!(
                        "The target device ({}) is outdated. {}",
                        phone_version, msg
                    ))
                };

                warn!(%addr, %device_id, %target_device_id, "cross-version incompatible: {error_msg}");
                let err = ServerMessage::version_error(code, &error_msg);
                let json = serde_json::to_string(&err).unwrap();
                let _ = ws_tx.send(Message::Text(json.into())).await;
                let _ = ws_tx.close().await;
                return;
            }
        }
    }

    // Register controller, and tell the cluster responses for this device go here too
    let mut event_rx = connections.register_controller(target_device_id).await;
    state.watch_device(target_device_id).await;

    // Subscribe to response broadcast
    let mut response_rx = connections.subscribe_responses();

    // Send auth_ok with phone status
    let auth_ok = ServerMessage::auth_ok_controller(phone_connected);
    let json = serde_json::to_string(&auth_ok).unwrap();
    if ws_tx.send(Message::Text(json.into())).await.is_err() {
        return;
    }

    info!(%addr, device_id, target_device_id, phone_connected, "controller connected");

    // Main connection loop
    let mut heartbeat = interval(HEARTBEAT_INTERVAL);
    let mut last_pong = tokio::time::Instant::now();
    let target_device_id_owned = target_device_id.to_string();
    let drain = connections.drain_signal(&format!("ctrl:{}:{addr}", target_device_id));
    tokio::pin!(drain);

    loop {
        tokio::select! {
            _ = &mut drain => {
                info!(device_id, "draining: closing controller connection");
                let _ = ws_tx.send(drain_close_frame()).await;
                break;
            }

            // Incoming message from controller
            msg = ws_rx.next() => {
                match msg {
                    Some(Ok(Message::Text(text))) => {
                        // Try to parse as controller command
                        match parse_controller_message(&text) {
                            Ok(ctrl_cmd) => {
                                // Check usage limit before enqueuing
                                match usage.check_and_record(api_key, firebase_uid, &ctrl_cmd.cmd, Some(&target_device_id_owned)).await {
                                    UsageCheck::Allowed => {}
                                    UsageCheck::LimitReached { current, limit } => {
                                        let err = ServerMessage::error(format!(
                                            "Daily usage limit reached ({}/{}). Please upgrade your plan.",
                                            current, limit
                                        ));
                                        let json = serde_json::to_string(&err).unwrap();
                                        let _ = ws_tx.send(Message::Text(json.into())).await;
                                        continue;
                                    }
                                }

                                // Enqueue command in state backend
                                match state.enqueue_command(&target_device_id_owned, ctrl_cmd.cmd, ctrl_cmd.params).await {
                                    Ok(command) => {
                                        // Send command to phone via Connections
                                        let cmd_json = serde_json::to_string(&command).unwrap();
                                        let sent = connections.send_to_phone(&target_device_id_owned, &cmd_json).await
                                            || state.forward_to_phone(&target_device_id_owned, &cmd_json).await;

                                        if !sent {
                                            // Phone not connected — command is queued
                                            warn!(device_id, target_device_id = %target_device_id_owned, "phone not connected, command queued");
                                        }

                                        // Send cmd_accepted to controller
                                        let accepted = ServerMessage::cmd_accepted(command.id);
                                        let json = serde_json::to_string(&accepted).unwrap();
                                        if ws_tx.send(Message::Text(json.into())).await.is_err() {
                                            break;
                                        }
                                    }
                                    Err(e) => {
                                        error!(device_id, "failed to enqueue command: {e}");
                                        let err = ServerMessage::error(format!("failed to enqueue: {e}"));
                                        let json = serde_json::to_string(&err).unwrap();
                                        let _ = ws_tx.send(Message::Text(json.into())).await;
                                    }
                                }
                            }
                            Err(_) => {
                                // Check for pong
                                if let Ok(v) = serde_json::from_str::<serde_json::Value>(&text) {
                                    if v.get("type").and_then(|t| t.as_str()) == Some("pong") {
                                        last_pong = tokio::time::Instant::now();
                                        continue;
                                    }
                                }
                                warn!(device_id, "failed to parse controller message");
                            }
                        }
                    }
                    Some(Ok(Message::Pong(_))) => {
                        last_pong = tokio::time::Instant::now();
                    }
                    Some(Ok(Message::Close(_))) | None => {
                        info!(device_id, "controller connection closed");
                        break;
                    }
                    Some(Err(e)) => {
                        warn!(device_id, "controller websocket error: {e}");
                        break;
                    }
                    _ => {}
                }
            }

            // Events from Connections (phone_status changes)
            Some(event_json) = event_rx.recv() => {
                if ws_tx.send(Message::Text(event_json.into())).await.is_err() {
                    break;
                }
            }

            // Response broadcast — relay matching responses to this controller
            Ok((resp_device_id, _cmd_id, resp_json)) = response_rx.recv() => {
                if resp_device_id == target_device_id_owned {
                    if ws_tx.send(Message::Text(resp_json.into())).await.is_err() {
                        break;
                    }
                }
            }

            // Heartbeat tick
            _ = heartbeat.tick() => {
                if last_pong.elapsed() > HEARTBEAT_TIMEOUT {
                    warn!(device_id, "controller heartbeat timeout");
                    break;
                }
                let ping = ServerMessage::ping();
                let json = serde_json::to_string(&ping).unwrap();
                if ws_tx.send(Message::Text(json.into())).await.is_err() {
                    break;
                }
                state.watch_device(&target_device_id_owned).await;
            }
        }
    }

    // Flush any buffered usage data for this controller's API key
    usage.flush_key(api_key).await;

    // Cleanup: dropping the receiver closes this controller's channel; if it was
    // the last controller here for the device, stop receiving its forwards.
    drop(event_rx);
    if !connections.has_live_controllers(&target_device_id_owned).await {
        state.unwatch_device(&target_device_id_owned).await;
    }
    let _ = ws_tx.close().await;
    info!(%addr, device_id, "controller disconnected");
}

/// Handle SSE connection: authenticate, register, stream events.
async fn handle_sse(
    mut writer: tokio::net::tcp::OwnedWriteHalf,
    addr: SocketAddr,
    req: &HttpRequest,
    connections: Arc<Connections>,
    auth: Arc<dyn AuthBackend>,
    state: Arc<dyn StateBackend>,
) {
    use tokio::io::AsyncWriteExt;

    let device_id = match req.query.get("device_id") {
        Some(id) if !id.is_empty() => id.replace('-', ""),
        _ => {
            let body = r#"{"error":"missing device_id query parameter"}"#;
            let resp = format!(
                "HTTP/1.1 400 Bad Request\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                body.len(), body
            );
            let _ = writer.write_all(resp.as_bytes()).await;
            let _ = writer.shutdown().await;
            return;
        }
    };

    // Auth: extract Bearer token
    let token = req.headers.get("authorization")
        .and_then(|v| v.strip_prefix("Bearer ").or_else(|| v.strip_prefix("bearer ")))
        .map(|s| s.to_string());
    let token = match token {
        Some(t) if !t.is_empty() => t,
        _ => {
            let body = r#"{"error":"missing or invalid Authorization header"}"#;
            let resp = format!(
                "HTTP/1.1 401 Unauthorized\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                body.len(), body
            );
            let _ = writer.write_all(resp.as_bytes()).await;
            let _ = writer.shutdown().await;
            return;
        }
    };

    if let Err(e) = auth.verify_token(&token).await.map(|_| ()) {
        warn!(%addr, %device_id, "SSE auth failed: {e}");
        let body = r#"{"error":"invalid token"}"#;
        let resp = format!(
            "HTTP/1.1 401 Unauthorized\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
            body.len(), body
        );
        let _ = writer.write_all(resp.as_bytes()).await;
        let _ = writer.shutdown().await;
        return;
    }

    if let Err(e) = auth.verify_device(&device_id).await {
        warn!(%addr, %device_id, "SSE device verification failed: {e}");
        let body = r#"{"error":"device not allowed"}"#;
        let resp = format!(
            "HTTP/1.1 403 Forbidden\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
            body.len(), body
        );
        let _ = writer.write_all(resp.as_bytes()).await;
        let _ = writer.shutdown().await;
        return;
    }

    info!(%addr, %device_id, "SSE client connected");

    // Write SSE response headers
    let headers = "HTTP/1.1 200 OK\r\n\
        Content-Type: text/event-stream\r\n\
        Cache-Control: no-cache\r\n\
        Connection: keep-alive\r\n\
        Access-Control-Allow-Origin: *\r\n\r\n";
    if writer.write_all(headers.as_bytes()).await.is_err() {
        return;
    }

    // Send initial connected event
    let ts = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis();
    let connected_event = format!("data: {{\"type\":\"connected\",\"timestamp\":{}}}\n\n", ts);
    if writer.write_all(connected_event.as_bytes()).await.is_err() {
        return;
    }

    // Register SSE client (closing any stream it still has on another worker)
    state.evict_elsewhere(&device_id, "sse").await;
    let (sse_id, mut event_rx) = connections.register_sse(&device_id).await;
    if let Err(e) = state.set_presence(&device_id, "sse").await {
        warn!(%device_id, "failed to set sse presence: {e}");
    }

    // Stream loop
    let mut heartbeat = interval(HEARTBEAT_INTERVAL);
    let drain = connections.drain_signal(&format!("sse:{device_id}"));
    tokio::pin!(drain);

    loop {
        tokio::select! {
            // Draining: end the stream; the client reconnects to another worker
            _ = &mut drain => {
                info!(%device_id, "draining: closing SSE stream");
                break;
            }
            event = event_rx.recv() => {
                match event {
                    Some(data) => {
                        let line = format!("data: {}\n\n", data);
                        if writer.write_all(line.as_bytes()).await.is_err() {
                            break;
                        }
                    }
                    None => {
                        // Replaced by a newer stream for this device (here or on
                        // another worker). Tell the client not to reconnect.
                        let _ = writer
                            .write_all(b"data: {\"type\":\"replaced\",\"reason\":\"another connection for this device_id\"}\n\n")
                            .await;
                        break;
                    }
                }
            }
            _ = heartbeat.tick() => {
                if writer.write_all(b": heartbeat\n\n").await.is_err() {
                    break;
                }
                let _ = state.set_presence(&device_id, "sse").await;
            }
        }
    }

    // Cleanup
    // Only the current stream clears presence; a replaced one leaves its successor alone.
    if connections.unregister_sse(&device_id, sse_id).await {
        let _ = state.clear_presence(&device_id, "sse").await;
    }
    let _ = writer.shutdown().await;
    info!(%addr, %device_id, "SSE client disconnected");
}

/// Handle POST /notify: push an event to a specific device's SSE stream.
async fn handle_notify(
    mut writer: tokio::net::tcp::OwnedWriteHalf,
    addr: SocketAddr,
    body: &str,
    headers: &HashMap<String, String>,
    connections: Arc<Connections>,
    auth: Arc<dyn AuthBackend>,
    state: Arc<dyn StateBackend>,
) {
    use tokio::io::AsyncWriteExt;

    // Verify notify_secret if configured
    if let Some(expected) = auth.notify_secret() {
        let token = headers.get("authorization")
            .and_then(|v| v.strip_prefix("Bearer ").or_else(|| v.strip_prefix("bearer ")));
        match token {
            Some(t) if t == expected => {} // ok
            _ => {
                warn!(%addr, "POST /notify rejected: invalid or missing notify_secret");
                let resp_body = r#"{"error":"unauthorized"}"#;
                let resp = format!(
                    "HTTP/1.1 401 Unauthorized\r\nContent-Type: application/json\r\nContent-Length: {}\r\nAccess-Control-Allow-Origin: *\r\nConnection: close\r\n\r\n{}",
                    resp_body.len(), resp_body
                );
                let _ = writer.write_all(resp.as_bytes()).await;
                let _ = writer.shutdown().await;
                return;
            }
        }
    }

    let parsed: serde_json::Value = match serde_json::from_str(body) {
        Ok(v) => v,
        Err(_) => {
            let resp_body = r#"{"error":"invalid JSON body"}"#;
            let resp = format!(
                "HTTP/1.1 400 Bad Request\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                resp_body.len(), resp_body
            );
            let _ = writer.write_all(resp.as_bytes()).await;
            let _ = writer.shutdown().await;
            return;
        }
    };

    let device_id = match parsed.get("device_id").and_then(|v| v.as_str()) {
        Some(id) if !id.is_empty() => id.replace('-', ""),
        _ => {
            let resp_body = r#"{"error":"missing device_id"}"#;
            let resp = format!(
                "HTTP/1.1 400 Bad Request\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                resp_body.len(), resp_body
            );
            let _ = writer.write_all(resp.as_bytes()).await;
            let _ = writer.shutdown().await;
            return;
        }
    };

    // Build event JSON — add timestamp if not present
    let event = if parsed.get("timestamp").is_none() {
        let ts = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap_or_default()
            .as_millis();
        let mut obj = parsed.clone();
        obj.as_object_mut().unwrap().insert("timestamp".to_string(), serde_json::json!(ts));
        obj.to_string()
    } else {
        parsed.to_string()
    };

    // A "connect" wake-up tells the device to open a WebSocket. If it already
    // has one on this worker, waking it only makes it reconnect, which drops
    // the live connection and can replay in-flight commands (running them
    // twice). Skip it.
    let is_connect = parsed.get("type").and_then(|v| v.as_str()) == Some("connect");
    if is_connect
        && (connections.is_phone_connected(&device_id).await
            || state.phone_connected_elsewhere(&device_id).await)
    {
        info!(%addr, %device_id, "skipping connect wake-up: phone already connected");
        let resp_body = r#"{"ok":true,"skipped":"already connected"}"#;
        let resp = format!(
            "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nAccess-Control-Allow-Origin: *\r\nConnection: close\r\n\r\n{}",
            resp_body.len(), resp_body
        );
        let _ = writer.write_all(resp.as_bytes()).await;
        let _ = writer.shutdown().await;
        return;
    }

    let sent = connections.send_sse_event(&device_id, &event).await
        || state.forward_sse(&device_id, &event).await;

    let (status, resp_body) = if sent {
        info!(%addr, %device_id, "SSE event delivered via /notify");
        ("200 OK", r#"{"ok":true}"#.to_string())
    } else {
        warn!(%addr, %device_id, "SSE event failed: device not connected");
        ("404 Not Found", r#"{"error":"device not connected"}"#.to_string())
    };

    let resp = format!(
        "HTTP/1.1 {}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nAccess-Control-Allow-Origin: *\r\nConnection: close\r\n\r\n{}",
        status, resp_body.len(), resp_body
    );
    let _ = writer.write_all(resp.as_bytes()).await;
    let _ = writer.shutdown().await;
}
