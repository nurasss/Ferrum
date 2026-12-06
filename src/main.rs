use std::{
    collections::HashSet,
    convert::Infallible,
    env, fmt,
    fs::File,
    io::BufReader,
    net::IpAddr,
    str::FromStr,
    sync::{
        atomic::{AtomicBool, AtomicI64, AtomicUsize, Ordering},
        Arc, Mutex,
    },
    time::Duration,
};

use anyhow::{Context, Result};
use argon2::{
    password_hash::{
        rand_core::{OsRng, RngCore},
        PasswordHasher, SaltString,
    },
    Argon2,
};
use axum::{
    extract::{Path, Query, State},
    http::{
        header::{COOKIE, ORIGIN, REFERER, SET_COOKIE},
        HeaderMap, HeaderValue, StatusCode,
    },
    response::{
        sse::{Event, KeepAlive, Sse},
        Html, IntoResponse,
    },
    routing::{get, post},
    Form, Json, Router,
};
use chrono::{DateTime, Utc};
use futures::{stream, StreamExt};
use hmac::{Hmac, Mac};
use mail_parser::{Addr, Address, MessageParser};
use rustls_pki_types::ServerName;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use sqlx::{
    postgres::{PgConnectOptions, PgListener, PgPoolOptions},
    PgPool,
};
use tokio::{
    io::{AsyncBufReadExt, AsyncWriteExt, BufReader as TokioBufReader},
    net::TcpStream,
    sync::{broadcast, watch, Notify, Semaphore},
    time::MissedTickBehavior,
};
use tokio_rustls::TlsConnector;
use tracing::{error, info, warn};

#[derive(Clone)]
struct SmtpConfig {
    host: String,
    port: u16,
    from_addr: String,
}

#[derive(Clone)]
struct AppState {
    pool: PgPool,
    events_tx: broadcast::Sender<ServerEvent>,
    mailbox_id: i64,
    folder_id: i64,
    sse_stream_delay_ms: u64,
    expected_origin: OriginParts,
    auth_token_secret: Option<Vec<u8>>,
    outbox_notify: Arc<Notify>,
    lease: Option<Arc<LeaseState>>,
}

struct LeaseState {
    worker_id: String,
    enabled: bool,
    ttl_ms: u64,
    renew_ms: u64,
    status: Mutex<String>,
    current_generation: AtomicI64,
    last_known_generation: AtomicI64,
    heartbeat_paused: AtomicBool,
    hold_before_reconcile: AtomicBool,
    waiting_before_reconcile: AtomicBool,
    reconcile_gate: Notify,
    hold_listener_reconnect: AtomicBool,
    waiting_listener_reconnect: AtomicBool,
    listener_subscribed: AtomicBool,
    listener_reconnect_count: AtomicUsize,
    listener_reconnect_gate: Notify,
}

impl LeaseState {
    fn set_status(&self, s: &str) {
        *self.status.lock().unwrap() = s.to_string();
    }
}

#[derive(Serialize)]
struct LeaseStatusResponse {
    worker_id: String,
    status: String,
    current_generation: i64,
    last_known_generation: i64,
    heartbeat_paused: bool,
    waiting_before_reconcile: bool,
    waiting_listener_reconnect: bool,
    listener_subscribed: bool,
    listener_reconnect_count: usize,
}

#[derive(Serialize)]
struct ProbeStaleWriteResponse {
    rows_affected: u64,
    generation_used: i64,
}

#[derive(Debug, Clone)]
enum ServerEvent {
    NewMessage(MessageDto),
    Resync {
        reason: &'static str,
        uidvalidity: Option<i64>,
    },
}

#[derive(Debug, Serialize)]
struct ResyncPayload {
    reason: &'static str,
    #[serde(skip_serializing_if = "Option::is_none")]
    skipped: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    uidvalidity: Option<i64>,
}

#[derive(Debug, Clone, Serialize, sqlx::FromRow)]
struct MessageDto {
    id: i64,
    uidvalidity: i64,
    uid: i64,
    message_id: Option<String>,
    subject: String,
    from_addr: String,
    received_at: DateTime<Utc>,
}

#[derive(Debug, Clone, Serialize, sqlx::FromRow)]
struct SessionDto {
    id: i64,
    created_at: DateTime<Utc>,
    expires_at: DateTime<Utc>,
    is_current: bool,
}

#[derive(Clone)]
struct ImapConfig {
    host: String,
    port: u16,
    user: String,
    pass: String,
    use_tls: bool,
    tls_server_name: Option<String>,
    tls_ca_cert: Option<String>,
}

impl fmt::Debug for ImapConfig {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("ImapConfig")
            .field("host", &self.host)
            .field("port", &self.port)
            .field("user", &self.user)
            .field("pass", &"[REDACTED]")
            .field("use_tls", &self.use_tls)
            .field("tls_server_name", &self.tls_server_name)
            .field("tls_ca_cert", &self.tls_ca_cert)
            .finish()
    }
}

fn is_local_host_name(host: &str) -> bool {
    let trimmed = host.trim();
    if trimmed.eq_ignore_ascii_case("localhost")
        || trimmed == "127.0.0.1"
        || trimmed == "::1"
        || trimmed == "[::1]"
    {
        return true;
    }
    let bare = trimmed.trim_start_matches('[').trim_end_matches(']');
    bare.parse::<IpAddr>()
        .map(|ip| ip.is_loopback())
        .unwrap_or(false)
}

impl ImapConfig {
    fn from_lookup<F>(lookup: F, capacity_bench: bool) -> Result<Self>
    where
        F: Fn(&str) -> Option<String>,
    {
        let host = lookup("IMAP_HOST")
            .map(|v| v.trim().to_string())
            .filter(|v| !v.is_empty())
            .unwrap_or_else(|| "127.0.0.1".to_string());
        let is_local = is_local_host_name(&host);

        let use_tls = match lookup("IMAP_TLS")
            .map(|v| v.trim().to_string())
            .filter(|v| !v.is_empty())
        {
            Some(raw) => match raw.to_ascii_lowercase().as_str() {
                "1" | "true" | "yes" => true,
                "0" | "false" | "no" => false,
                _ => anyhow::bail!(
                    "invalid IMAP_TLS value {:?}: expected true/false/1/0/yes/no",
                    raw
                ),
            },
            None => !is_local,
        };

        if !use_tls && !is_local {
            anyhow::bail!(
                "IMAP_TLS=false is only allowed for local loopback hosts (got IMAP_HOST={host})"
            );
        }

        if capacity_bench && !is_local {
            anyhow::bail!(
                "CAPACITY_BENCH=1 is only allowed for local loopback IMAP hosts (got IMAP_HOST={host})"
            );
        }

        let port = match lookup("IMAP_PORT")
            .map(|v| v.trim().to_string())
            .filter(|v| !v.is_empty())
        {
            Some(raw) => {
                let parsed: u16 = raw.parse().map_err(|_| {
                    anyhow::anyhow!(
                        "invalid IMAP_PORT value {:?}: expected integer 1..=65535",
                        raw
                    )
                })?;
                if parsed == 0 {
                    anyhow::bail!("invalid IMAP_PORT value \"0\": expected integer 1..=65535");
                }
                parsed
            }
            None => {
                if use_tls {
                    993
                } else {
                    1143
                }
            }
        };

        let user_opt = lookup("IMAP_USER")
            .map(|v| v.trim().to_string())
            .filter(|v| !v.is_empty());
        let pass_opt = lookup("IMAP_PASS").filter(|v| !v.is_empty());

        let (user, pass) = if !is_local && !capacity_bench {
            let user = user_opt.ok_or_else(|| {
                anyhow::anyhow!(
                    "IMAP_USER is required when connecting to external IMAP host {host}"
                )
            })?;
            let pass = pass_opt.ok_or_else(|| {
                anyhow::anyhow!(
                    "IMAP_PASS is required when connecting to external IMAP host {host}"
                )
            })?;
            (user, pass)
        } else {
            (
                user_opt.unwrap_or_else(|| "test@postern.local".to_string()),
                pass_opt.unwrap_or_else(|| "testpass123".to_string()),
            )
        };

        Ok(Self {
            host,
            port,
            user,
            pass,
            use_tls,
            tls_server_name: lookup("IMAP_TLS_SERVER_NAME")
                .map(|v| v.trim().to_string())
                .filter(|v| !v.is_empty()),
            tls_ca_cert: lookup("IMAP_TLS_CA_CERT")
                .map(|v| v.trim().to_string())
                .filter(|v| !v.is_empty()),
        })
    }
}

struct BenchTracker {
    pool: PgPool,
    events_tx: broadcast::Sender<ServerEvent>,
    base_imap: ImapConfig,
    connect_sem: Arc<Semaphore>,
    target_count: AtomicUsize,
    spawned_count: Mutex<usize>,
    idle_mailboxes: Mutex<HashSet<usize>>,
    active_connections: AtomicUsize,
    connect_errors: AtomicUsize,
    reconnects: AtomicUsize,
}

impl BenchTracker {
    fn mark_idle(&self, idx: usize, is_idle: bool) {
        let mut guard = self.idle_mailboxes.lock().unwrap();
        if is_idle {
            guard.insert(idx);
        } else {
            guard.remove(&idx);
        }
    }
}

#[derive(Deserialize)]
struct ScaleRequest {
    target: usize,
}

#[derive(Serialize)]
struct BenchStatusResponse {
    target: usize,
    spawned_count: usize,
    ready_count: usize,
    active_connections: usize,
    connect_errors: usize,
    reconnects: usize,
    missing_sample: Vec<usize>,
}

#[tokio::main]
async fn main() -> Result<()> {
    dotenvy::dotenv().ok();

    tracing_subscriber::fmt()
        .with_env_filter(
            env::var("RUST_LOG").unwrap_or_else(|_| "postern_w0=info,sqlx=warn".to_string()),
        )
        .init();

    let capacity_bench = env::var("CAPACITY_BENCH").as_deref() == Ok("1");
    let imap_cfg = ImapConfig::from_lookup(|k| env::var(k).ok(), capacity_bench)?;

    let database_url = env::var("DATABASE_URL").unwrap_or_else(|_| {
        "postgres://postern:postern_dev_password@127.0.0.1:5432/postern_w0".to_string()
    });
    let http_bind = env::var("HTTP_BIND").unwrap_or_else(|_| "127.0.0.1:3000".to_string());
    let smtp = env::var("SMTP_HOST")
        .ok()
        .map(|h| h.trim().to_string())
        .filter(|h| !h.is_empty())
        .map(|host| {
            let port = env::var("SMTP_PORT")
                .ok()
                .and_then(|v| v.parse::<u16>().ok())
                .filter(|&p| p > 0)
                .unwrap_or(1025);
            let from_addr = env::var("SMTP_FROM")
                .ok()
                .map(|v| v.trim().to_string())
                .filter(|v| !v.is_empty())
                .unwrap_or_else(|| "noreply@ferrum.local".to_string());
            SmtpConfig {
                host,
                port,
                from_addr,
            }
        });
    let smtp_timeout_ms = env::var("SMTP_TIMEOUT_MS")
        .ok()
        .and_then(|v| v.parse::<u64>().ok())
        .filter(|&n| n > 0)
        .unwrap_or(3000);
    let outbox_retry_delay_ms = env::var("OUTBOX_RETRY_DELAY_MS")
        .ok()
        .and_then(|v| v.parse::<u64>().ok())
        .filter(|&n| n > 0)
        .unwrap_or(2000);
    let outbox_lease_ms = env::var("OUTBOX_LEASE_MS")
        .ok()
        .and_then(|v| v.parse::<u64>().ok())
        .filter(|&n| n > 0)
        .unwrap_or_else(|| smtp_timeout_ms.saturating_add(5000).max(10_000));
    let outbox_test_hold_after_claim_ms = env::var("OUTBOX_TEST_HOLD_AFTER_CLAIM_MS")
        .ok()
        .and_then(|v| v.parse::<u64>().ok())
        .unwrap_or(0);
    let auth_token_secret = load_auth_token_secret();
    let outbox_notify = Arc::new(Notify::new());
    let expected_origin = match env::var("APP_ORIGIN") {
        Ok(val) if !val.trim().is_empty() => OriginParts::parse(&val, false)
            .context("APP_ORIGIN must be a valid http(s)://host[:port] origin")?,
        _ => {
            let fallback = format!("http://{http_bind}");
            OriginParts::parse(&fallback, false)
                .context("HTTP_BIND must form a valid http://host:port origin")?
        }
    };

    let db_max_conns = env::var("DB_MAX_CONNECTIONS")
        .ok()
        .and_then(|v| v.parse::<u32>().ok())
        .filter(|&n| n > 0)
        .unwrap_or(10);

    let pool = PgPoolOptions::new()
        .max_connections(db_max_conns)
        .connect(&database_url)
        .await
        .context("failed to connect to PostgreSQL")?;

    preflight_check_0005_user_email_conflicts(&pool).await?;

    sqlx::migrate!("./migrations")
        .run(&pool)
        .await
        .context("failed to run migrations")?;
    info!("PostgreSQL migrations applied");

    let broadcast_capacity = env::var("SSE_BROADCAST_CAPACITY")
        .ok()
        .and_then(|v| v.parse::<usize>().ok())
        .filter(|&n| n > 0)
        .unwrap_or(256);
    let sse_stream_delay_ms = env::var("SSE_STREAM_DELAY_MS")
        .ok()
        .and_then(|v| v.parse::<u64>().ok())
        .unwrap_or(0);
    let (events_tx, _) = broadcast::channel::<ServerEvent>(broadcast_capacity);

    let worker_id = env::var("WORKER_ID")
        .ok()
        .map(|v| v.trim().to_string())
        .filter(|v| !v.is_empty())
        .unwrap_or_else(|| format!("worker-{}", std::process::id()));
    let lease_enabled = env::var("MAILBOX_LEASE")
        .map(|v| matches!(v.trim().to_ascii_lowercase().as_str(), "1" | "true" | "yes"))
        .unwrap_or(false);
    let lease_ttl_ms = env::var("LEASE_TTL_MS")
        .ok()
        .and_then(|v| v.parse::<u64>().ok())
        .filter(|&n| n > 0)
        .unwrap_or(2000);
    let lease_renew_ms = env::var("LEASE_RENEW_MS")
        .ok()
        .and_then(|v| v.parse::<u64>().ok())
        .filter(|&n| n > 0)
        .unwrap_or((lease_ttl_ms / 4).max(200));
    let lease_test_endpoints = env::var("LEASE_TEST_ENDPOINTS")
        .map(|v| matches!(v.trim().to_ascii_lowercase().as_str(), "1" | "true" | "yes"))
        .unwrap_or(false);
    let hold_before_reconcile = lease_test_endpoints
        && env::var("HOLD_BEFORE_RECONCILE")
            .map(|v| matches!(v.trim().to_ascii_lowercase().as_str(), "1" | "true" | "yes"))
            .unwrap_or(false);

    let app = if capacity_bench {
        let concurrency = env::var("CAPACITY_CONNECT_CONCURRENCY")
            .ok()
            .and_then(|v| v.parse::<usize>().ok())
            .filter(|&n| n > 0)
            .unwrap_or(25);
        let tracker = Arc::new(BenchTracker {
            pool: pool.clone(),
            events_tx,
            base_imap: imap_cfg,
            connect_sem: Arc::new(Semaphore::new(concurrency)),
            target_count: AtomicUsize::new(0),
            spawned_count: Mutex::new(0),
            idle_mailboxes: Mutex::new(HashSet::new()),
            active_connections: AtomicUsize::new(0),
            connect_errors: AtomicUsize::new(0),
            reconnects: AtomicUsize::new(0),
        });
        info!("Started in CAPACITY_BENCH mode (connect_concurrency={concurrency})");
        Router::new()
            .route("/_bench/scale", post(bench_scale_handler))
            .route("/_bench/status", get(bench_status_handler))
            .with_state(tracker)
    } else {
        let (mailbox_id, folder_id) = ensure_mailbox_and_inbox(&pool, &imap_cfg).await?;

        let lease_state = if lease_enabled {
            Some(Arc::new(LeaseState {
                worker_id: worker_id.clone(),
                enabled: true,
                ttl_ms: lease_ttl_ms,
                renew_ms: lease_renew_ms,
                status: Mutex::new("standby".to_string()),
                current_generation: AtomicI64::new(0),
                last_known_generation: AtomicI64::new(0),
                heartbeat_paused: AtomicBool::new(false),
                hold_before_reconcile: AtomicBool::new(hold_before_reconcile),
                waiting_before_reconcile: AtomicBool::new(false),
                reconcile_gate: Notify::new(),
                hold_listener_reconnect: AtomicBool::new(false),
                waiting_listener_reconnect: AtomicBool::new(false),
                listener_subscribed: AtomicBool::new(false),
                listener_reconnect_count: AtomicUsize::new(0),
                listener_reconnect_gate: Notify::new(),
            }))
        } else {
            None
        };

        let worker_pool = pool.clone();
        let worker_tx = events_tx.clone();
        let worker_cfg = imap_cfg.clone();
        let worker_lease = lease_state.clone();
        let worker_id_for_worker = worker_id.clone();
        tokio::spawn(async move {
            run_imap_worker(
                worker_pool,
                worker_tx,
                worker_cfg,
                mailbox_id,
                folder_id,
                None,
                worker_lease,
                worker_id_for_worker,
            )
            .await;
        });

        let listen_db_url = database_url.clone();
        let listen_tx = events_tx.clone();
        let listen_worker_id = worker_id.clone();
        let listen_lease = lease_state.clone();
        tokio::spawn(async move {
            run_pg_mailbox_listener(
                listen_db_url,
                listen_tx,
                mailbox_id,
                folder_id,
                listen_worker_id,
                listen_lease,
            )
            .await;
        });

        let outbox_pool = pool.clone();
        let outbox_origin = expected_origin.clone();
        let outbox_smtp = smtp.clone();
        let outbox_secret = auth_token_secret.clone();
        let outbox_notify_worker = outbox_notify.clone();
        tokio::spawn(async move {
            run_verification_outbox_worker(
                outbox_pool,
                outbox_origin,
                outbox_smtp,
                outbox_secret,
                outbox_notify_worker,
                Duration::from_millis(smtp_timeout_ms),
                outbox_retry_delay_ms,
                outbox_lease_ms,
                outbox_test_hold_after_claim_ms,
            )
            .await;
        });

        let state = Arc::new(AppState {
            pool,
            events_tx,
            mailbox_id,
            folder_id,
            sse_stream_delay_ms,
            expected_origin,
            auth_token_secret,
            outbox_notify,
            lease: lease_state,
        });

        let mut router = Router::new()
            .route("/", get(index_handler))
            .route("/api/v1/messages", get(list_messages_handler))
            .route("/api/v1/events", get(sse_events_handler))
            .route("/api/v1/logout", post(logout_handler))
            .route("/api/v1/sessions", get(list_sessions_handler))
            .route("/api/v1/sessions/{id}/revoke", post(revoke_session_handler))
            .route("/api/v1/auth/register", post(register_handler))
            .route(
                "/auth/verify",
                get(verify_get_handler).post(verify_post_handler),
            );
        if lease_test_endpoints {
            router = router
                .route("/_lease/status", get(lease_status_handler))
                .route("/_lease/pause_heartbeat", post(lease_pause_handler))
                .route("/_lease/probe_stale_write", post(lease_probe_stale_handler))
                .route(
                    "/_lease/hold_before_reconcile",
                    post(lease_hold_reconcile_handler),
                )
                .route(
                    "/_lease/release_reconcile",
                    post(lease_release_reconcile_handler),
                )
                .route(
                    "/_lease/hold_listener_reconnect",
                    post(lease_hold_listener_reconnect_handler),
                )
                .route(
                    "/_lease/release_listener_reconnect",
                    post(lease_release_listener_reconnect_handler),
                );
        }
        router.with_state(state)
    };

    let listener = tokio::net::TcpListener::bind(&http_bind)
        .await
        .with_context(|| format!("failed to bind {http_bind}"))?;
    info!("HTTP/SSE server listening on http://{http_bind}");

    axum::serve(listener, app)
        .with_graceful_shutdown(shutdown_signal())
        .await
        .context("axum server error")?;

    Ok(())
}

async fn shutdown_signal() {
    let _ = tokio::signal::ctrl_c().await;
    info!("Shutdown signal received");
}

async fn ensure_mailbox_and_inbox(pool: &PgPool, cfg: &ImapConfig) -> Result<(i64, i64)> {
    let mailbox_id: i64 = sqlx::query_scalar(
        r#"
        INSERT INTO mailboxes (email, imap_host, imap_port)
        VALUES ($1, $2, $3)
        ON CONFLICT (lower(imap_host), imap_port, email) DO UPDATE
            SET email = mailboxes.email
        RETURNING id
        "#,
    )
    .bind(cfg.user.trim())
    .bind(cfg.host.trim())
    .bind(cfg.port as i32)
    .fetch_one(pool)
    .await?;

    let folder_id: i64 = sqlx::query_scalar(
        r#"
        INSERT INTO folders (mailbox_id, name)
        VALUES ($1, 'INBOX')
        ON CONFLICT (mailbox_id, name) DO UPDATE
            SET name = EXCLUDED.name
        RETURNING id
        "#,
    )
    .bind(mailbox_id)
    .fetch_one(pool)
    .await?;

    Ok((mailbox_id, folder_id))
}

#[derive(Deserialize)]
struct RegisterRequest {
    email: String,
    password: String,
}

#[derive(Deserialize)]
struct VerifyQuery {
    token: Option<String>,
}

#[derive(Deserialize)]
struct VerifyForm {
    token: String,
}

fn normalize_and_validate_email(raw: &str) -> Option<String> {
    let trimmed = raw.trim().to_ascii_lowercase();
    if trimmed.is_empty()
        || trimmed.len() > 254
        || trimmed.chars().any(|c| c.is_whitespace() || c.is_control())
    {
        return None;
    }
    let (local, domain) = trimmed.split_once('@')?;
    if local.is_empty()
        || domain.is_empty()
        || domain.contains('@')
        || !domain.contains('.')
        || domain.starts_with('.')
        || domain.ends_with('.')
        || domain.contains("..")
    {
        return None;
    }
    Some(trimmed)
}

fn validate_password(raw: &str) -> bool {
    let len = raw.chars().count();
    (8..=1024).contains(&len)
}

fn is_valid_hex_token(raw: &str) -> bool {
    let t = raw.trim();
    !t.is_empty() && t.len() <= 128 && t.chars().all(|c| c.is_ascii_hexdigit())
}

const MIN_AUTH_TOKEN_SECRET_BYTES: usize = 32;

type HmacSha256 = Hmac<Sha256>;

fn load_auth_token_secret() -> Option<Vec<u8>> {
    match env::var("AUTH_TOKEN_SECRET") {
        Ok(val) if val.len() >= MIN_AUTH_TOKEN_SECRET_BYTES => Some(val.into_bytes()),
        Ok(_) => {
            warn!(
                min_bytes = MIN_AUTH_TOKEN_SECRET_BYTES,
                "AUTH_TOKEN_SECRET is too weak; registration and verification outbox delivery are disabled"
            );
            None
        }
        Err(_) => {
            warn!(
                min_bytes = MIN_AUTH_TOKEN_SECRET_BYTES,
                "AUTH_TOKEN_SECRET is not set; registration and verification outbox delivery are disabled"
            );
            None
        }
    }
}

fn generate_verification_nonce() -> Vec<u8> {
    let mut buf = vec![0u8; 32];
    OsRng.fill_bytes(&mut buf);
    buf
}

fn generate_lease_owner() -> String {
    let mut buf = [0u8; 16];
    OsRng.fill_bytes(&mut buf);
    let mut out = String::with_capacity(32);
    for b in buf {
        out.push_str(&format!("{b:02x}"));
    }
    out
}

fn derive_verification_token(secret: &[u8], user_id: i64, nonce: &[u8]) -> String {
    let mut mac =
        HmacSha256::new_from_slice(secret).expect("HMAC-SHA-256 accepts keys of any size");
    mac.update(&user_id.to_be_bytes());
    mac.update(nonce);
    let result = mac.finalize().into_bytes();
    let mut out = String::with_capacity(64);
    for b in result {
        out.push_str(&format!("{b:02x}"));
    }
    out
}

fn sha256_token_bytes(token: &str) -> Vec<u8> {
    Sha256::digest(token.as_bytes()).to_vec()
}

async fn hash_password_argon2id(password: String) -> Result<String> {
    tokio::task::spawn_blocking(move || {
        let salt = SaltString::generate(&mut OsRng);
        Argon2::default()
            .hash_password(password.as_bytes(), &salt)
            .map(|h| h.to_string())
            .map_err(|e| anyhow::anyhow!("argon2id hash failed: {e}"))
    })
    .await?
}

async fn read_smtp_response(
    reader: &mut TokioBufReader<tokio::net::tcp::ReadHalf<'_>>,
) -> Result<u16> {
    let mut line = String::new();
    loop {
        line.clear();
        let n = reader.read_line(&mut line).await?;
        if n == 0 {
            anyhow::bail!("unexpected EOF from SMTP server");
        }
        let trimmed = line.trim_end_matches(['\r', '\n']);
        if trimmed.len() < 3 {
            anyhow::bail!("malformed SMTP response");
        }
        let code: u16 = trimmed[..3].parse()?;
        if trimmed.as_bytes().get(3) != Some(&b'-') {
            return Ok(code);
        }
    }
}

async fn send_verification_smtp(smtp: &SmtpConfig, to_addr: &str, verify_url: &str) -> Result<()> {
    let addr = format!("{}:{}", smtp.host, smtp.port);
    let mut stream = TcpStream::connect(&addr)
        .await
        .context("SMTP connect failed")?;
    let (rh, mut wh) = stream.split();
    let mut reader = TokioBufReader::new(rh);

    let greeting = read_smtp_response(&mut reader).await?;
    if greeting != 220 {
        anyhow::bail!("SMTP unexpected greeting {greeting}");
    }

    for (cmd, expected) in [
        ("EHLO ferrum.local\r\n".to_string(), 250u16),
        (format!("MAIL FROM:<{}>\r\n", smtp.from_addr), 250u16),
        (format!("RCPT TO:<{to_addr}>\r\n"), 250u16),
        ("DATA\r\n".to_string(), 354u16),
    ] {
        wh.write_all(cmd.as_bytes()).await?;
        let code = read_smtp_response(&mut reader).await?;
        if code != expected {
            anyhow::bail!("SMTP command rejected with {code}");
        }
    }

    let body = format!(
        "From: Ferrum <{}>\r\n\
         To: <{to_addr}>\r\n\
         Subject: Подтвердите email в Ferrum\r\n\
         Content-Type: text/plain; charset=utf-8\r\n\
         \r\n\
         Для подтверждения email в Ferrum перейдите по ссылке (действует 24 часа):\r\n\
         {verify_url}\r\n\
         .\r\n",
        smtp.from_addr
    );
    wh.write_all(body.as_bytes()).await?;
    let data_code = read_smtp_response(&mut reader).await?;
    if data_code != 250 {
        anyhow::bail!("SMTP DATA rejected with {data_code}");
    }
    let _ = wh.write_all(b"QUIT\r\n").await;
    Ok(())
}

async fn schedule_outbox_retry(
    pool: &PgPool,
    job_id: i64,
    user_id: i64,
    lease_owner: &str,
    attempts: i32,
    retry_base_ms: u64,
    err_msg: &str,
) {
    let shift = (attempts.max(0) as u32).min(5);
    let backoff_ms = retry_base_ms.saturating_mul(1u64 << shift).min(60_000) as i64;
    warn!(
        job_id,
        user_id,
        attempts = attempts + 1,
        backoff_ms,
        error = %err_msg,
        "Verification email delivery deferred; scheduling retry"
    );
    match sqlx::query(
        r#"
        UPDATE email_verification_outbox
        SET attempts = attempts + 1,
            next_attempt_at = now() + ($3::bigint * interval '1 millisecond'),
            last_error = $4,
            lease_owner = NULL,
            lease_expires_at = NULL
        WHERE id = $1
          AND sent_at IS NULL
          AND lease_owner = $2
          AND lease_expires_at > now()
        "#,
    )
    .bind(job_id)
    .bind(lease_owner)
    .bind(backoff_ms)
    .bind(err_msg)
    .execute(pool)
    .await
    {
        Ok(res) if res.rows_affected() == 0 => {
            warn!(
                job_id,
                user_id, "Outbox lease expired or lost before retry update"
            );
        }
        Ok(_) => {}
        Err(err) => {
            error!(
                job_id,
                user_id, "Outbox retry schedule update failed: {err:?}"
            );
        }
    }
}

#[allow(clippy::too_many_arguments)]
async fn run_verification_outbox_worker(
    pool: PgPool,
    expected_origin: OriginParts,
    smtp: Option<SmtpConfig>,
    auth_token_secret: Option<Vec<u8>>,
    outbox_notify: Arc<Notify>,
    smtp_timeout: Duration,
    retry_base_ms: u64,
    lease_ms: u64,
    hold_after_claim_ms: u64,
) {
    loop {
        let Some(secret) = auth_token_secret.as_deref() else {
            tokio::select! {
                _ = outbox_notify.notified() => {}
                _ = tokio::time::sleep(Duration::from_millis(1000)) => {}
            }
            continue;
        };

        type OutboxJobRow = (i64, i64, String, Vec<u8>, i32);
        let lease_owner = generate_lease_owner();
        let claim_result: Result<Option<OutboxJobRow>> = async {
            let mut tx = pool.begin().await?;
            let row: Option<OutboxJobRow> = sqlx::query_as(
                r#"
                WITH candidate AS (
                    SELECT o.id
                    FROM email_verification_outbox o
                    WHERE o.sent_at IS NULL
                      AND o.next_attempt_at <= now()
                      AND (o.lease_expires_at IS NULL OR o.lease_expires_at <= now())
                    ORDER BY o.next_attempt_at ASC, o.id ASC
                    FOR UPDATE SKIP LOCKED
                    LIMIT 1
                )
                UPDATE email_verification_outbox o
                SET lease_owner = $1,
                    lease_expires_at = now() + ($2::bigint * interval '1 millisecond')
                FROM candidate, users u
                WHERE o.id = candidate.id
                  AND u.id = o.user_id
                RETURNING o.id, o.user_id, u.email, o.token_nonce, o.attempts
                "#,
            )
            .bind(&lease_owner)
            .bind(lease_ms as i64)
            .fetch_optional(&mut *tx)
            .await?;
            tx.commit().await?;
            Ok(row)
        }
        .await;

        let job = match claim_result {
            Ok(row) => row,
            Err(err) => {
                error!("Outbox atomic claim failed: {err:?}");
                tokio::time::sleep(Duration::from_millis(500)).await;
                continue;
            }
        };

        let Some((job_id, user_id, email, token_nonce, attempts)) = job else {
            tokio::select! {
                _ = outbox_notify.notified() => {}
                _ = tokio::time::sleep(Duration::from_millis(250)) => {}
            }
            continue;
        };

        if hold_after_claim_ms > 0 {
            tokio::time::sleep(Duration::from_millis(hold_after_claim_ms)).await;
        }

        let token = derive_verification_token(secret, user_id, &token_nonce);
        let token_hash = sha256_token_bytes(&token);
        let hash_matches: bool = match sqlx::query_scalar(
            r#"
            SELECT EXISTS(
                SELECT 1
                FROM email_verification_tokens
                WHERE user_id = $1
                  AND token_hash = $2
                  AND used_at IS NULL
                  AND expires_at > now()
            )
            "#,
        )
        .bind(user_id)
        .bind(&token_hash)
        .fetch_one(&pool)
        .await
        {
            Ok(exists) => exists,
            Err(err) => {
                error!(job_id, user_id, "Outbox token hash check failed: {err:?}");
                schedule_outbox_retry(
                    &pool,
                    job_id,
                    user_id,
                    &lease_owner,
                    attempts,
                    retry_base_ms,
                    "Outbox token hash verification query failed",
                )
                .await;
                continue;
            }
        };

        if !hash_matches {
            let reason = "Computed verification token hash does not match stored active token (AUTH_TOKEN_SECRET mismatch or token unavailable)";
            warn!(job_id, user_id, "{reason}");
            schedule_outbox_retry(
                &pool,
                job_id,
                user_id,
                &lease_owner,
                attempts,
                retry_base_ms,
                reason,
            )
            .await;
            continue;
        }

        let delivery_result = match smtp.as_ref() {
            None => Err("SMTP_HOST not configured".to_string()),
            Some(cfg) => {
                let verify_url = format!(
                    "{}/auth/verify?token={token}",
                    expected_origin.as_url_base()
                );
                match tokio::time::timeout(
                    smtp_timeout,
                    send_verification_smtp(cfg, &email, &verify_url),
                )
                .await
                {
                    Ok(Ok(())) => Ok(()),
                    Ok(Err(err)) => Err(format!("SMTP error: {err}")),
                    Err(_) => Err(format!(
                        "SMTP attempt timed out after {}ms",
                        smtp_timeout.as_millis()
                    )),
                }
            }
        };

        match delivery_result {
            Ok(()) => {
                match sqlx::query(
                    r#"
                    UPDATE email_verification_outbox
                    SET sent_at = now(),
                        last_error = NULL,
                        lease_owner = NULL,
                        lease_expires_at = NULL
                    WHERE id = $1
                      AND sent_at IS NULL
                      AND lease_owner = $2
                      AND lease_expires_at > now()
                    "#,
                )
                .bind(job_id)
                .bind(&lease_owner)
                .execute(&pool)
                .await
                {
                    Ok(res) if res.rows_affected() == 0 => {
                        warn!(
                            job_id,
                            user_id,
                            "Outbox lease expired or lost before sent_at update; duplicate delivery possible"
                        );
                    }
                    Ok(_) => {
                        info!(job_id, user_id, "Verification email delivered via outbox");
                    }
                    Err(err) => {
                        error!(job_id, user_id, "Outbox mark sent failed: {err:?}");
                    }
                }
            }
            Err(err_msg) => {
                schedule_outbox_retry(
                    &pool,
                    job_id,
                    user_id,
                    &lease_owner,
                    attempts,
                    retry_base_ms,
                    &err_msg,
                )
                .await;
            }
        }
    }
}

async fn register_handler(
    State(state): State<Arc<AppState>>,
    Json(req): Json<RegisterRequest>,
) -> impl IntoResponse {
    let Some(email) = normalize_and_validate_email(&req.email) else {
        return (
            StatusCode::BAD_REQUEST,
            Json(serde_json::json!({"error": "Некорректный email"})),
        )
            .into_response();
    };
    if !validate_password(&req.password) {
        return (
            StatusCode::BAD_REQUEST,
            Json(serde_json::json!({"error": "Пароль должен содержать от 8 до 1024 символов"})),
        )
            .into_response();
    }

    let Some(auth_token_secret) = state.auth_token_secret.as_deref() else {
        error!("Registration rejected: AUTH_TOKEN_SECRET is not configured with a strong key");
        return (
            StatusCode::SERVICE_UNAVAILABLE,
            Json(serde_json::json!({
                "error": "Регистрация временно недоступна: не настроен ключ подписи токенов."
            })),
        )
            .into_response();
    };

    let password_hash = match hash_password_argon2id(req.password).await {
        Ok(h) => h,
        Err(err) => {
            error!("Password hashing failed: {err:?}");
            return StatusCode::INTERNAL_SERVER_ERROR.into_response();
        }
    };

    let nonce = generate_verification_nonce();
    let mut tx = match state.pool.begin().await {
        Ok(t) => t,
        Err(err) => {
            error!("Register tx begin failed: {err:?}");
            return StatusCode::INTERNAL_SERVER_ERROR.into_response();
        }
    };

    let inserted_user: Option<i64> = match sqlx::query_scalar(
        r#"
        INSERT INTO users (email, password_hash)
        VALUES ($1, $2)
        ON CONFLICT (lower(email)) DO NOTHING
        RETURNING id
        "#,
    )
    .bind(&email)
    .bind(&password_hash)
    .fetch_optional(&mut *tx)
    .await
    {
        Ok(id) => id,
        Err(err) => {
            error!("Register user insert failed: {err:?}");
            return StatusCode::INTERNAL_SERVER_ERROR.into_response();
        }
    };

    if let Some(user_id) = inserted_user {
        let token = derive_verification_token(auth_token_secret, user_id, &nonce);
        if let Err(err) = sqlx::query(
            r#"
            INSERT INTO email_verification_tokens (user_id, token_hash, expires_at)
            VALUES ($1, sha256(convert_to($2, 'UTF8')), now() + interval '24 hours')
            "#,
        )
        .bind(user_id)
        .bind(&token)
        .execute(&mut *tx)
        .await
        {
            error!("Verification token insert failed: {err:?}");
            return StatusCode::INTERNAL_SERVER_ERROR.into_response();
        }

        if let Err(err) = sqlx::query(
            r#"
            INSERT INTO email_verification_outbox (user_id, token_nonce)
            VALUES ($1, $2)
            ON CONFLICT (user_id) DO NOTHING
            "#,
        )
        .bind(user_id)
        .bind(&nonce)
        .execute(&mut *tx)
        .await
        {
            error!("Verification outbox insert failed: {err:?}");
            return StatusCode::INTERNAL_SERVER_ERROR.into_response();
        }

        if let Err(err) = tx.commit().await {
            error!("Register tx commit failed: {err:?}");
            return StatusCode::INTERNAL_SERVER_ERROR.into_response();
        }
        state.outbox_notify.notify_one();
    } else {
        let _ = tx.rollback().await;
    }

    (
        StatusCode::ACCEPTED,
        Json(serde_json::json!({
            "ok": true,
            "message": "Если адрес доступен для регистрации, на него отправлено письмо для подтверждения."
        })),
    )
        .into_response()
}

async fn verify_get_handler(Query(query): Query<VerifyQuery>) -> impl IntoResponse {
    let token = query.token.unwrap_or_default().trim().to_string();
    if !is_valid_hex_token(&token) {
        return (
            StatusCode::BAD_REQUEST,
            Html("<!doctype html><html lang=\"ru\"><meta charset=\"utf-8\"><title>Ferrum</title><body><h1>Некорректная ссылка подтверждения</h1></body></html>".to_string()),
        )
            .into_response();
    }

    let html = format!(
        "<!doctype html><html lang=\"ru\"><head><meta charset=\"utf-8\"><title>Подтверждение почты — Ferrum</title></head>\
         <body style=\"font-family:system-ui,sans-serif;max-width:480px;margin:3rem auto;padding:0 1rem\">\
         <h1>Подтверждение email в Ferrum</h1>\
         <p>Нажмите кнопку ниже, чтобы завершить подтверждение адреса.</p>\
         <form method=\"POST\" action=\"/auth/verify\">\
         <input type=\"hidden\" name=\"token\" value=\"{token}\" />\
         <button type=\"submit\" style=\"padding:0.6rem 1.2rem;font-size:1rem;cursor:pointer\">Подтвердить почту</button>\
         </form></body></html>"
    );
    (StatusCode::OK, Html(html)).into_response()
}

async fn verify_post_handler(
    State(state): State<Arc<AppState>>,
    headers: HeaderMap,
    Form(form): Form<VerifyForm>,
) -> impl IntoResponse {
    if (headers.contains_key(ORIGIN) || headers.contains_key(REFERER))
        && !is_same_origin(&state.expected_origin, &headers)
    {
        return StatusCode::FORBIDDEN.into_response();
    }

    let token = form.token.trim();
    if !is_valid_hex_token(token) {
        return (
            StatusCode::BAD_REQUEST,
            Html("<!doctype html><html lang=\"ru\"><meta charset=\"utf-8\"><title>Ferrum</title><body><h1>Ссылка недействительна, уже использована или устарела.</h1></body></html>".to_string()),
        )
            .into_response();
    }

    let mut tx = match state.pool.begin().await {
        Ok(t) => t,
        Err(err) => {
            error!("Verify tx begin failed: {err:?}");
            return StatusCode::INTERNAL_SERVER_ERROR.into_response();
        }
    };

    let verified_user: Option<i64> = match sqlx::query_scalar(
        r#"
        UPDATE email_verification_tokens
        SET used_at = now()
        WHERE token_hash = sha256(convert_to($1, 'UTF8'))
          AND used_at IS NULL
          AND expires_at > now()
        RETURNING user_id
        "#,
    )
    .bind(token)
    .fetch_optional(&mut *tx)
    .await
    {
        Ok(uid) => uid,
        Err(err) => {
            error!("Verify token update failed: {err:?}");
            return StatusCode::INTERNAL_SERVER_ERROR.into_response();
        }
    };

    let Some(user_id) = verified_user else {
        let _ = tx.rollback().await;
        return (
            StatusCode::BAD_REQUEST,
            Html("<!doctype html><html lang=\"ru\"><meta charset=\"utf-8\"><title>Ferrum</title><body><h1>Ссылка недействительна, уже использована или устарела.</h1></body></html>".to_string()),
        )
            .into_response();
    };

    if let Err(err) = sqlx::query(
        r#"
        UPDATE users
        SET email_verified_at = COALESCE(email_verified_at, now())
        WHERE id = $1
        "#,
    )
    .bind(user_id)
    .execute(&mut *tx)
    .await
    {
        error!("Verify user update failed: {err:?}");
        return StatusCode::INTERNAL_SERVER_ERROR.into_response();
    }

    if let Err(err) = tx.commit().await {
        error!("Verify tx commit failed: {err:?}");
        return StatusCode::INTERNAL_SERVER_ERROR.into_response();
    }

    (
        StatusCode::OK,
        Html("<!doctype html><html lang=\"ru\"><meta charset=\"utf-8\"><title>Ferrum</title><body><h1>Почта подтверждена</h1><p>Теперь вы можете войти в Ferrum.</p></body></html>".to_string()),
    )
        .into_response()
}

async fn preflight_check_0005_user_email_conflicts(pool: &PgPool) -> Result<()> {
    let has_users_and_missing_idx: bool = sqlx::query_scalar(
        "SELECT to_regclass('public.users') IS NOT NULL AND to_regclass('public.idx_users_email_lower') IS NULL",
    )
    .fetch_one(pool)
    .await
    .context("failed to inspect users/idx_users_email_lower before migration 0005")?;

    if !has_users_and_missing_idx {
        return Ok(());
    }

    let conflicts: Vec<Vec<i64>> = sqlx::query_scalar(
        r#"
        SELECT array_agg(id ORDER BY id)::bigint[] AS conflict_ids
        FROM users
        GROUP BY lower(email)
        HAVING COUNT(*) > 1
        ORDER BY MIN(id)
        LIMIT 5
        "#,
    )
    .fetch_all(pool)
    .await
    .context("failed to check case-insensitive duplicate emails in users before migration 0005")?;

    if !conflicts.is_empty() {
        let summary = conflicts
            .iter()
            .map(|ids| format!("{ids:?}"))
            .collect::<Vec<_>>()
            .join(", ");
        anyhow::bail!(
            "Migration 0005 blocked: found case-insensitive duplicate user accounts in 'users' \
             (conflicting user IDs: {summary}). Resolve conflicting accounts manually before upgrading; \
             no data was modified."
        );
    }

    Ok(())
}

async fn index_handler() -> Html<&'static str> {
    Html(include_str!("../static/index.html"))
}

const SESSION_COOKIE_NAME: &str = "ferrum_session";

fn extract_session_token(headers: &HeaderMap) -> Option<&str> {
    for val in headers.get_all(COOKIE) {
        let Ok(raw) = val.to_str() else {
            continue;
        };
        for part in raw.split(';') {
            let trimmed = part.trim();
            if let Some((name, token)) = trimmed.split_once('=') {
                if name.trim() == SESSION_COOKIE_NAME {
                    let t = token.trim();
                    if !t.is_empty() {
                        return Some(t);
                    }
                }
            }
        }
    }
    None
}

#[derive(Clone, Debug, PartialEq, Eq)]
struct OriginParts {
    scheme: String,
    host: String,
    port: u16,
}

fn default_port_for_scheme(scheme: &str) -> u16 {
    if scheme == "https" {
        443
    } else {
        80
    }
}

impl OriginParts {
    fn as_url_base(&self) -> String {
        if self.port == default_port_for_scheme(&self.scheme) {
            format!("{}://{}", self.scheme, self.host)
        } else {
            format!("{}://{}:{}", self.scheme, self.host, self.port)
        }
    }

    /// Parses a full `http://` or `https://` origin (or URL when `allow_path` is true)
    /// into normalized `(scheme, host, effective_port)`.
    fn parse(raw: &str, allow_path: bool) -> Option<Self> {
        let trimmed = raw.trim();
        let (scheme, rest) = if let Some(r) = trimmed.strip_prefix("http://") {
            ("http", r)
        } else {
            let r = trimmed.strip_prefix("https://")?;
            ("https", r)
        };

        let authority = if allow_path {
            rest.split(['/', '?', '#']).next()?
        } else {
            if rest.contains(['/', '?', '#']) {
                return None;
            }
            rest
        };
        if authority.is_empty()
            || authority.contains('@')
            || authority.chars().any(char::is_whitespace)
        {
            return None;
        }

        let (host, port) = if let Some(after_bracket) = authority.strip_prefix('[') {
            let (ipv6, tail) = after_bracket.split_once(']')?;
            if ipv6.is_empty() {
                return None;
            }
            let port = if tail.is_empty() {
                default_port_for_scheme(scheme)
            } else {
                let port_str = tail.strip_prefix(':')?;
                port_str.parse::<u16>().ok()?
            };
            (format!("[{}]", ipv6.to_ascii_lowercase()), port)
        } else if let Some((h, port_str)) = authority.rsplit_once(':') {
            if h.is_empty() || h.contains(':') {
                return None;
            }
            (h.to_ascii_lowercase(), port_str.parse::<u16>().ok()?)
        } else {
            (
                authority.to_ascii_lowercase(),
                default_port_for_scheme(scheme),
            )
        };

        if port == 0 {
            return None;
        }
        Some(Self {
            scheme: scheme.to_string(),
            host,
            port,
        })
    }
}

/// Validates full `(scheme, host, effective_port)` origin against trusted app configuration.
fn is_same_origin(expected: &OriginParts, headers: &HeaderMap) -> bool {
    if let Some(fetch_site) = headers.get("sec-fetch-site").and_then(|v| v.to_str().ok()) {
        if fetch_site.eq_ignore_ascii_case("cross-site") {
            return false;
        }
    }

    if let Some(origin_val) = headers.get(ORIGIN) {
        let Ok(origin_str) = origin_val.to_str() else {
            return false;
        };
        return OriginParts::parse(origin_str, false).as_ref() == Some(expected);
    }

    if let Some(referer_val) = headers.get(REFERER) {
        let Ok(referer_str) = referer_val.to_str() else {
            return false;
        };
        return OriginParts::parse(referer_str, true).as_ref() == Some(expected);
    }

    false
}

fn clear_session_cookie_headers() -> HeaderMap {
    let mut resp_headers = HeaderMap::new();
    resp_headers.insert(
        SET_COOKIE,
        HeaderValue::from_static("ferrum_session=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"),
    );
    resp_headers
}

/// Verifies an opaque session cookie and returns `(session_id, user_id)` without requiring a mailbox.
async fn authorize_user_session(
    pool: &PgPool,
    headers: &HeaderMap,
) -> Result<(i64, i64), StatusCode> {
    let Some(token) = extract_session_token(headers) else {
        return Err(StatusCode::UNAUTHORIZED);
    };

    let row: Option<(i64, i64)> = sqlx::query_as(
        r#"
        SELECT id, user_id
        FROM sessions
        WHERE token_hash = sha256(convert_to($1, 'UTF8'))
          AND revoked_at IS NULL
          AND expires_at > now()
        "#,
    )
    .bind(token)
    .fetch_optional(pool)
    .await
    .map_err(|err| {
        error!("User session authorization query failed: {err:?}");
        StatusCode::INTERNAL_SERVER_ERROR
    })?;

    row.ok_or(StatusCode::UNAUTHORIZED)
}

async fn list_sessions_handler(
    State(state): State<Arc<AppState>>,
    headers: HeaderMap,
) -> impl IntoResponse {
    let (current_session_id, user_id) = match authorize_user_session(&state.pool, &headers).await {
        Ok(ids) => ids,
        Err(status) => return status.into_response(),
    };

    let rows = sqlx::query_as::<_, SessionDto>(
        r#"
        SELECT id, created_at, expires_at, (id = $2) AS is_current
        FROM sessions
        WHERE user_id = $1
          AND revoked_at IS NULL
          AND expires_at > now()
        ORDER BY is_current DESC, created_at DESC, id DESC
        "#,
    )
    .bind(user_id)
    .bind(current_session_id)
    .fetch_all(&state.pool)
    .await;

    match rows {
        Ok(list) => (StatusCode::OK, Json(list)).into_response(),
        Err(err) => {
            error!("Failed to query active sessions: {err:?}");
            StatusCode::INTERNAL_SERVER_ERROR.into_response()
        }
    }
}

async fn revoke_session_handler(
    State(state): State<Arc<AppState>>,
    Path(target_session_id): Path<i64>,
    headers: HeaderMap,
) -> impl IntoResponse {
    if !is_same_origin(&state.expected_origin, &headers) {
        return StatusCode::FORBIDDEN.into_response();
    }

    let (current_session_id, user_id) = match authorize_user_session(&state.pool, &headers).await {
        Ok(ids) => ids,
        Err(status) => return status.into_response(),
    };

    let res = sqlx::query(
        r#"
        UPDATE sessions
        SET revoked_at = now()
        WHERE id = $1
          AND user_id = $2
          AND revoked_at IS NULL
        "#,
    )
    .bind(target_session_id)
    .bind(user_id)
    .execute(&state.pool)
    .await;

    let result = match res {
        Ok(r) => r,
        Err(err) => {
            error!("Session revoke update failed: {err:?}");
            return StatusCode::INTERNAL_SERVER_ERROR.into_response();
        }
    };

    if result.rows_affected() == 0 {
        return StatusCode::NOT_FOUND.into_response();
    }

    if target_session_id == current_session_id {
        return (StatusCode::OK, clear_session_cookie_headers()).into_response();
    }

    StatusCode::OK.into_response()
}

async fn logout_handler(
    State(state): State<Arc<AppState>>,
    headers: HeaderMap,
) -> impl IntoResponse {
    if !is_same_origin(&state.expected_origin, &headers) {
        return StatusCode::FORBIDDEN.into_response();
    }

    if let Some(token) = extract_session_token(&headers) {
        if let Err(err) = sqlx::query(
            r#"
            UPDATE sessions
            SET revoked_at = now()
            WHERE token_hash = sha256(convert_to($1, 'UTF8'))
              AND revoked_at IS NULL
            "#,
        )
        .bind(token)
        .execute(&state.pool)
        .await
        {
            error!("Session logout update failed: {err:?}");
            return StatusCode::INTERNAL_SERVER_ERROR.into_response();
        }
    }

    (StatusCode::OK, clear_session_cookie_headers()).into_response()
}

/// Verifies an opaque session token and confirms the session user owns `mailbox_id`.
async fn authorize_session_token(
    pool: &PgPool,
    mailbox_id: i64,
    token: &str,
) -> Result<i64, StatusCode> {
    let row: Option<(i64, Option<i64>)> = sqlx::query_as(
        r#"
        SELECT s.user_id, mb.user_id
        FROM sessions s
        JOIN mailboxes mb ON mb.id = $2
        WHERE s.token_hash = sha256(convert_to($1, 'UTF8'))
          AND s.revoked_at IS NULL
          AND s.expires_at > now()
        "#,
    )
    .bind(token)
    .bind(mailbox_id)
    .fetch_optional(pool)
    .await
    .map_err(|err| {
        error!("Session authorization query failed: {err:?}");
        StatusCode::INTERNAL_SERVER_ERROR
    })?;

    let Some((session_user_id, mailbox_owner_id)) = row else {
        return Err(StatusCode::UNAUTHORIZED);
    };

    if mailbox_owner_id != Some(session_user_id) {
        return Err(StatusCode::FORBIDDEN);
    }

    Ok(session_user_id)
}

/// Verifies an opaque session cookie and confirms the session user owns this process's mailbox.
async fn authorize_mailbox_request(
    state: &AppState,
    headers: &HeaderMap,
) -> Result<i64, StatusCode> {
    let Some(token) = extract_session_token(headers) else {
        return Err(StatusCode::UNAUTHORIZED);
    };
    authorize_session_token(&state.pool, state.mailbox_id, token).await
}

async fn list_messages_handler(
    State(state): State<Arc<AppState>>,
    headers: HeaderMap,
) -> impl IntoResponse {
    if let Err(status) = authorize_mailbox_request(&state, &headers).await {
        return status.into_response();
    }

    let rows = sqlx::query_as::<_, MessageDto>(
        r#"
        SELECT m.id, m.uidvalidity, m.uid, m.message_id, m.subject, m.from_addr, m.received_at
        FROM messages m
        JOIN folders f ON f.id = m.folder_id
        WHERE m.mailbox_id = $1
          AND m.folder_id = $2
          AND m.uidvalidity = f.uidvalidity
        ORDER BY m.id DESC
        LIMIT 200
        "#,
    )
    .bind(state.mailbox_id)
    .bind(state.folder_id)
    .fetch_all(&state.pool)
    .await;

    match rows {
        Ok(list) => (StatusCode::OK, Json(list)).into_response(),
        Err(err) => {
            error!("Failed to query messages: {err:?}");
            StatusCode::INTERNAL_SERVER_ERROR.into_response()
        }
    }
}

fn serialize_resync_event(
    reason: &'static str,
    skipped: Option<u64>,
    uidvalidity: Option<i64>,
) -> Option<Event> {
    let payload = ResyncPayload {
        reason,
        skipped,
        uidvalidity,
    };
    match serde_json::to_string(&payload) {
        Ok(json) => Some(Event::default().event("resync").data(json)),
        Err(err) => {
            error!("Failed to serialize SSE resync: {err:?}");
            None
        }
    }
}

fn serialize_server_event(
    recv_res: Result<ServerEvent, broadcast::error::RecvError>,
) -> Option<Option<Event>> {
    match recv_res {
        Ok(ServerEvent::NewMessage(msg)) => match serde_json::to_string(&msg) {
            Ok(json) => Some(Some(
                Event::default()
                    .event("new_message")
                    .id(msg.id.to_string())
                    .data(json),
            )),
            Err(err) => {
                error!("Failed to serialize SSE message: {err:?}");
                Some(None)
            }
        },
        Ok(ServerEvent::Resync {
            reason,
            uidvalidity,
        }) => Some(serialize_resync_event(reason, None, uidvalidity)),
        Err(broadcast::error::RecvError::Lagged(skipped)) => {
            warn!(skipped, "SSE broadcast lagged; emitting resync");
            Some(serialize_resync_event("lagged", Some(skipped), None))
        }
        Err(broadcast::error::RecvError::Closed) => None,
    }
}

async fn sse_events_handler(
    State(state): State<Arc<AppState>>,
    headers: HeaderMap,
) -> impl IntoResponse {
    const SSE_KEEPALIVE_INTERVAL: Duration = Duration::from_secs(25);

    let Some(token) = extract_session_token(&headers).map(str::to_owned) else {
        return StatusCode::UNAUTHORIZED.into_response();
    };
    if let Err(status) = authorize_session_token(&state.pool, state.mailbox_id, &token).await {
        return status.into_response();
    }

    let rx = state.events_tx.subscribe();
    let mut auth_tick = tokio::time::interval(SSE_KEEPALIVE_INTERVAL);
    auth_tick.set_missed_tick_behavior(MissedTickBehavior::Delay);
    // Consume the immediate initial tick so the first idle re-check runs after 25s.
    auth_tick.tick().await;

    let stream = stream::unfold(
        (rx, auth_tick, state, token),
        |(mut rx, mut auth_tick, state, token)| async move {
            loop {
                tokio::select! {
                    _ = auth_tick.tick() => {
                        if let Err(status) = authorize_session_token(&state.pool, state.mailbox_id, &token).await {
                            warn!(?status, mailbox_id = state.mailbox_id, "Closing idle SSE stream after authorization check failed");
                            return None;
                        }
                    }
                    recv_res = rx.recv() => {
                        if state.sse_stream_delay_ms > 0 {
                            tokio::time::sleep(Duration::from_millis(state.sse_stream_delay_ms)).await;
                        }
                        if let Err(status) = authorize_session_token(&state.pool, state.mailbox_id, &token).await {
                            warn!(?status, mailbox_id = state.mailbox_id, "Closing SSE stream before event emission: authorization failed");
                            return None;
                        }
                        match serialize_server_event(recv_res) {
                            Some(Some(ev)) => {
                                return Some((Ok::<_, Infallible>(ev), (rx, auth_tick, state, token)));
                            }
                            Some(None) => continue,
                            None => return None,
                        }
                    }
                }
            }
        },
    );

    Sse::new(stream)
        .keep_alive(
            KeepAlive::new()
                .interval(SSE_KEEPALIVE_INTERVAL)
                .text("keepalive"),
        )
        .into_response()
}

async fn bench_scale_handler(
    State(tracker): State<Arc<BenchTracker>>,
    Json(req): Json<ScaleRequest>,
) -> Json<BenchStatusResponse> {
    tracker.target_count.store(req.target, Ordering::Relaxed);
    let mut to_spawn = Vec::new();
    {
        let mut spawned = tracker.spawned_count.lock().unwrap();
        if req.target > *spawned {
            for idx in (*spawned + 1)..=req.target {
                to_spawn.push(idx);
            }
            *spawned = req.target;
        }
    }

    for idx in to_spawn {
        let tr = Arc::clone(&tracker);
        tokio::spawn(async move {
            let mut cfg = tr.base_imap.clone();
            cfg.user = format!("bench-{idx:04}@postern.local");
            let (mailbox_id, folder_id) = loop {
                match ensure_mailbox_and_inbox(&tr.pool, &cfg).await {
                    Ok(ids) => break ids,
                    Err(err) => {
                        tr.connect_errors.fetch_add(1, Ordering::Relaxed);
                        error!("Bench mailbox {idx} DB init error: {err:#}");
                        tokio::time::sleep(Duration::from_secs(1)).await;
                    }
                }
            };
            run_imap_worker(
                tr.pool.clone(),
                tr.events_tx.clone(),
                cfg,
                mailbox_id,
                folder_id,
                Some((idx, Arc::clone(&tr))),
                None,
                format!("bench-{idx}"),
            )
            .await;
        });
    }

    bench_status_handler(State(tracker)).await
}

async fn bench_status_handler(
    State(tracker): State<Arc<BenchTracker>>,
) -> Json<BenchStatusResponse> {
    let target = tracker.target_count.load(Ordering::Relaxed);
    let spawned_count = *tracker.spawned_count.lock().unwrap();
    let (ready_count, missing_sample) = {
        let guard = tracker.idle_mailboxes.lock().unwrap();
        let mut missing = Vec::new();
        for idx in 1..=target {
            if !guard.contains(&idx) {
                missing.push(idx);
                if missing.len() >= 10 {
                    break;
                }
            }
        }
        (guard.len(), missing)
    };
    let active_connections = tracker.active_connections.load(Ordering::Relaxed);
    let connect_errors = tracker.connect_errors.load(Ordering::Relaxed);
    let reconnects = tracker.reconnects.load(Ordering::Relaxed);

    Json(BenchStatusResponse {
        target,
        spawned_count,
        ready_count,
        active_connections,
        connect_errors,
        reconnects,
        missing_sample,
    })
}

async fn lease_status_handler(State(state): State<Arc<AppState>>) -> impl IntoResponse {
    let Some(ref lease) = state.lease else {
        return StatusCode::NOT_FOUND.into_response();
    };
    Json(LeaseStatusResponse {
        worker_id: lease.worker_id.clone(),
        status: lease.status.lock().unwrap().clone(),
        current_generation: lease.current_generation.load(Ordering::Relaxed),
        last_known_generation: lease.last_known_generation.load(Ordering::Relaxed),
        heartbeat_paused: lease.heartbeat_paused.load(Ordering::Relaxed),
        waiting_before_reconcile: lease.waiting_before_reconcile.load(Ordering::Relaxed),
        waiting_listener_reconnect: lease.waiting_listener_reconnect.load(Ordering::Relaxed),
        listener_subscribed: lease.listener_subscribed.load(Ordering::Relaxed),
        listener_reconnect_count: lease.listener_reconnect_count.load(Ordering::Relaxed),
    })
    .into_response()
}

async fn lease_hold_listener_reconnect_handler(
    State(state): State<Arc<AppState>>,
) -> impl IntoResponse {
    let Some(ref lease) = state.lease else {
        return StatusCode::NOT_FOUND.into_response();
    };
    lease
        .waiting_listener_reconnect
        .store(false, Ordering::Relaxed);
    lease.hold_listener_reconnect.store(true, Ordering::Relaxed);
    StatusCode::OK.into_response()
}

async fn lease_release_listener_reconnect_handler(
    State(state): State<Arc<AppState>>,
) -> impl IntoResponse {
    let Some(ref lease) = state.lease else {
        return StatusCode::NOT_FOUND.into_response();
    };
    lease
        .hold_listener_reconnect
        .store(false, Ordering::Relaxed);
    lease.listener_reconnect_gate.notify_waiters();
    StatusCode::OK.into_response()
}

async fn lease_hold_reconcile_handler(State(state): State<Arc<AppState>>) -> impl IntoResponse {
    let Some(ref lease) = state.lease else {
        return StatusCode::NOT_FOUND.into_response();
    };
    lease
        .waiting_before_reconcile
        .store(false, Ordering::Relaxed);
    lease.hold_before_reconcile.store(true, Ordering::Relaxed);
    StatusCode::OK.into_response()
}

async fn lease_release_reconcile_handler(State(state): State<Arc<AppState>>) -> impl IntoResponse {
    let Some(ref lease) = state.lease else {
        return StatusCode::NOT_FOUND.into_response();
    };
    lease.hold_before_reconcile.store(false, Ordering::Relaxed);
    lease.reconcile_gate.notify_waiters();
    StatusCode::OK.into_response()
}

async fn lease_pause_handler(State(state): State<Arc<AppState>>) -> impl IntoResponse {
    let Some(ref lease) = state.lease else {
        return StatusCode::NOT_FOUND.into_response();
    };
    lease.heartbeat_paused.store(true, Ordering::Relaxed);
    StatusCode::OK.into_response()
}

async fn lease_probe_stale_handler(State(state): State<Arc<AppState>>) -> impl IntoResponse {
    let Some(ref lease) = state.lease else {
        return StatusCode::NOT_FOUND.into_response();
    };
    let gen = lease.last_known_generation.load(Ordering::Relaxed);
    let mut tx = match state.pool.begin().await {
        Ok(t) => t,
        Err(_) => return StatusCode::INTERNAL_SERVER_ERROR.into_response(),
    };
    let res = sqlx::query(
        "UPDATE mailboxes SET lease_expires_at = lease_expires_at WHERE id = $1 AND lease_owner = $2 AND lease_generation = $3",
    )
    .bind(state.mailbox_id)
    .bind(&lease.worker_id)
    .bind(gen)
    .execute(&mut *tx)
    .await;

    match res {
        Ok(r) => {
            let affected = r.rows_affected();
            if affected == 0 {
                let _ = tx.rollback().await;
            } else {
                let _ = tx.commit().await;
            }
            Json(ProbeStaleWriteResponse {
                rows_affected: affected,
                generation_used: gen,
            })
            .into_response()
        }
        Err(_) => StatusCode::INTERNAL_SERVER_ERROR.into_response(),
    }
}

async fn try_acquire_lease(
    pool: &PgPool,
    mailbox_id: i64,
    worker_id: &str,
    ttl_ms: u64,
) -> Result<Option<i64>> {
    let ttl_secs = (ttl_ms as f64) / 1000.0;
    let gen: Option<i64> = sqlx::query_scalar(
        r#"
        UPDATE mailboxes
        SET lease_owner = $2,
            lease_expires_at = now() + make_interval(secs => $3),
            lease_generation = lease_generation + 1
        WHERE id = $1
          AND (lease_owner IS NULL OR lease_expires_at <= now())
        RETURNING lease_generation
        "#,
    )
    .bind(mailbox_id)
    .bind(worker_id)
    .bind(ttl_secs)
    .fetch_optional(pool)
    .await?;
    Ok(gen)
}

async fn renew_lease(
    pool: &PgPool,
    mailbox_id: i64,
    worker_id: &str,
    generation: i64,
    ttl_ms: u64,
) -> Result<bool> {
    let ttl_secs = (ttl_ms as f64) / 1000.0;
    let res = sqlx::query(
        r#"
        UPDATE mailboxes
        SET lease_expires_at = now() + make_interval(secs => $4)
        WHERE id = $1
          AND lease_owner = $2
          AND lease_generation = $3
        "#,
    )
    .bind(mailbox_id)
    .bind(worker_id)
    .bind(generation)
    .bind(ttl_secs)
    .execute(pool)
    .await?;
    Ok(res.rows_affected() == 1)
}

#[allow(clippy::too_many_arguments)]
async fn run_imap_worker(
    pool: PgPool,
    events_tx: broadcast::Sender<ServerEvent>,
    cfg: ImapConfig,
    mailbox_id: i64,
    folder_id: i64,
    bench: Option<(usize, Arc<BenchTracker>)>,
    lease: Option<Arc<LeaseState>>,
    worker_id: String,
) {
    let mut ever_connected = false;
    loop {
        let (lease_gen, mut hb_handle, lease_lost_rx) = if let Some(ref ls) = lease {
            if ls.enabled {
                ls.set_status("standby");
                ls.current_generation.store(0, Ordering::Relaxed);
                let gen = loop {
                    match try_acquire_lease(&pool, mailbox_id, &ls.worker_id, ls.ttl_ms).await {
                        Ok(Some(g)) => break g,
                        Ok(None) => tokio::time::sleep(Duration::from_millis(100)).await,
                        Err(err) => {
                            error!("Lease acquire error for {}: {err:#}", ls.worker_id);
                            tokio::time::sleep(Duration::from_millis(250)).await;
                        }
                    }
                };
                ls.current_generation.store(gen, Ordering::Relaxed);
                ls.last_known_generation.store(gen, Ordering::Relaxed);
                ls.set_status("owner_connecting");
                info!("Worker {} acquired mailbox lease gen={gen}", ls.worker_id);

                let (lost_tx, lost_rx) = watch::channel(false);
                let hb_pool = pool.clone();
                let hb_ls = Arc::clone(ls);
                let handle = tokio::spawn(async move {
                    loop {
                        tokio::time::sleep(Duration::from_millis(hb_ls.renew_ms)).await;
                        if hb_ls.heartbeat_paused.load(Ordering::Relaxed) {
                            continue;
                        }
                        match renew_lease(&hb_pool, mailbox_id, &hb_ls.worker_id, gen, hb_ls.ttl_ms)
                            .await
                        {
                            Ok(true) => {}
                            Ok(false) => {
                                warn!("Worker {} lost mailbox lease gen={gen}", hb_ls.worker_id);
                                hb_ls.set_status("lease_lost");
                                let _ = lost_tx.send(true);
                                break;
                            }
                            Err(err) => {
                                warn!("Worker {} lease renew error: {err:#}", hb_ls.worker_id);
                            }
                        }
                    }
                });
                (Some(gen), Some(handle), Some(lost_rx))
            } else {
                (None, None, None)
            }
        } else {
            (None, None, None)
        };

        if ever_connected {
            if let Some((idx, ref tr)) = bench {
                warn!("IMAP worker {idx} waking up for reconnect");
                tr.reconnects.fetch_add(1, Ordering::Relaxed);
            }
        }
        let lease_ctx = lease
            .as_ref()
            .zip(lease_gen)
            .map(|(ls, gen)| (Arc::clone(ls), gen));

        let res = sync_and_idle_once(
            &pool,
            &events_tx,
            &cfg,
            mailbox_id,
            folder_id,
            bench.as_ref(),
            &mut ever_connected,
            lease_ctx,
            lease_lost_rx,
            &worker_id,
        )
        .await;

        if let Some(h) = hb_handle.take() {
            h.abort();
        }
        if let Some(ref ls) = lease {
            ls.current_generation.store(0, Ordering::Relaxed);
        }

        if let Err(err) = res {
            if let Some((idx, ref tr)) = bench {
                tr.mark_idle(idx, false);
                tr.connect_errors.fetch_add(1, Ordering::Relaxed);
                warn!("IMAP worker {idx} error: {err:#}; reconnecting in 1s");
                tokio::time::sleep(Duration::from_secs(1)).await;
            } else {
                error!("IMAP worker error: {err:#}; reconnecting in 2s");
                tokio::time::sleep(Duration::from_secs(2)).await;
            }
        }
    }
}

struct BenchConnGuard {
    idx: usize,
    tracker: Arc<BenchTracker>,
}

impl Drop for BenchConnGuard {
    fn drop(&mut self) {
        self.tracker.mark_idle(self.idx, false);
        self.tracker
            .active_connections
            .fetch_sub(1, Ordering::Relaxed);
    }
}

fn build_tls_connector(ca_cert_path: Option<&str>) -> Result<TlsConnector> {
    let mut root_store = rustls::RootCertStore::empty();
    root_store.extend(webpki_roots::TLS_SERVER_ROOTS.iter().cloned());

    if let Some(path) = ca_cert_path {
        let file =
            File::open(path).with_context(|| format!("failed to open IMAP_TLS_CA_CERT {path}"))?;
        let mut reader = BufReader::new(file);
        let certs = rustls_pemfile::certs(&mut reader)
            .collect::<std::result::Result<Vec<_>, _>>()
            .with_context(|| format!("failed to parse PEM certs from {path}"))?;
        if certs.is_empty() {
            anyhow::bail!("no certificates found in IMAP_TLS_CA_CERT {path}");
        }
        for cert in certs {
            root_store
                .add(cert)
                .with_context(|| format!("invalid CA certificate in {path}"))?;
        }
    }

    let config = rustls::ClientConfig::builder()
        .with_root_certificates(root_store)
        .with_no_client_auth();
    Ok(TlsConnector::from(Arc::new(config)))
}

#[allow(clippy::too_many_arguments)]
async fn sync_and_idle_once(
    pool: &PgPool,
    events_tx: &broadcast::Sender<ServerEvent>,
    cfg: &ImapConfig,
    mailbox_id: i64,
    folder_id: i64,
    bench: Option<&(usize, Arc<BenchTracker>)>,
    ever_connected: &mut bool,
    lease_ctx: Option<(Arc<LeaseState>, i64)>,
    lease_lost_rx: Option<watch::Receiver<bool>>,
    worker_id: &str,
) -> Result<()> {
    let permit = if let Some((_, tr)) = bench {
        Some(tr.connect_sem.acquire().await?)
    } else {
        None
    };

    let addr = format!("{}:{}", cfg.host, cfg.port);
    let tcp_stream = TcpStream::connect(&addr)
        .await
        .with_context(|| format!("failed to connect to IMAP {addr}"))?;

    if cfg.use_tls {
        let connector = build_tls_connector(cfg.tls_ca_cert.as_deref())?;
        let server_name_str = cfg.tls_server_name.as_deref().unwrap_or(&cfg.host);
        let server_name = ServerName::try_from(server_name_str.to_string())
            .map_err(|_| anyhow::anyhow!("invalid TLS server name: {server_name_str}"))?;
        let tls_stream = connector
            .connect(server_name, tcp_stream)
            .await
            .context("IMAP TLS handshake failed")?;
        let client = async_imap::Client::new(tls_stream);
        run_imap_session_loop(
            client,
            pool,
            events_tx,
            cfg,
            mailbox_id,
            folder_id,
            bench,
            ever_connected,
            permit,
            lease_ctx,
            lease_lost_rx,
            worker_id,
        )
        .await
    } else {
        let peer_ip = tcp_stream
            .peer_addr()
            .context("failed to inspect IMAP peer address")?
            .ip();
        if !peer_ip.is_loopback() {
            anyhow::bail!("refusing plain IMAP connection to non-loopback address {peer_ip}");
        }
        let client = async_imap::Client::new(tcp_stream);
        run_imap_session_loop(
            client,
            pool,
            events_tx,
            cfg,
            mailbox_id,
            folder_id,
            bench,
            ever_connected,
            permit,
            lease_ctx,
            lease_lost_rx,
            worker_id,
        )
        .await
    }
}

#[allow(clippy::too_many_arguments)]
async fn run_imap_session_loop<S>(
    mut client: async_imap::Client<S>,
    pool: &PgPool,
    events_tx: &broadcast::Sender<ServerEvent>,
    cfg: &ImapConfig,
    mailbox_id: i64,
    folder_id: i64,
    bench: Option<&(usize, Arc<BenchTracker>)>,
    ever_connected: &mut bool,
    permit: Option<tokio::sync::SemaphorePermit<'_>>,
    lease_ctx: Option<(Arc<LeaseState>, i64)>,
    mut lease_lost_rx: Option<watch::Receiver<bool>>,
    worker_id: &str,
) -> Result<()>
where
    S: tokio::io::AsyncRead + tokio::io::AsyncWrite + Unpin + Send + std::fmt::Debug,
{
    // Read initial greeting
    let _greeting = client.read_response().await;

    let mut session = client
        .login(&cfg.user, &cfg.pass)
        .await
        .map_err(|(e, _)| anyhow::anyhow!("IMAP login failed: {e}"))?;

    let mbox = session
        .select("INBOX")
        .await
        .context("IMAP SELECT INBOX failed")?;

    drop(permit);

    *ever_connected = true;
    let _conn_guard = bench.map(|(idx, tr)| {
        tr.active_connections.fetch_add(1, Ordering::Relaxed);
        BenchConnGuard {
            idx: *idx,
            tracker: Arc::clone(tr),
        }
    });

    let server_uidvalidity = mbox.uid_validity.unwrap_or(0) as i64;
    if let Some((ref ls, _)) = lease_ctx {
        if ls.hold_before_reconcile.load(Ordering::Relaxed) {
            ls.waiting_before_reconcile.store(true, Ordering::Relaxed);
            ls.set_status("paused_before_reconcile");
            while ls.hold_before_reconcile.load(Ordering::Relaxed) {
                ls.reconcile_gate.notified().await;
            }
            ls.waiting_before_reconcile.store(false, Ordering::Relaxed);
        }
    }
    let lease_fence = lease_ctx
        .as_ref()
        .map(|(ls, gen)| (ls.worker_id.as_str(), *gen));

    let (mut last_synced_uid, uidvalidity_changed) = reconcile_uidvalidity(
        pool,
        mailbox_id,
        folder_id,
        server_uidvalidity,
        lease_fence,
        worker_id,
    )
    .await?;

    if bench.is_none() {
        info!(
            "IMAP connected to INBOX (tls={}, uidvalidity={}, last_synced_uid={})",
            cfg.use_tls, server_uidvalidity, last_synced_uid
        );
    }

    if uidvalidity_changed {
        let _ = events_tx.send(ServerEvent::Resync {
            reason: "uidvalidity_changed",
            uidvalidity: Some(server_uidvalidity),
        });
    }

    // Initial catch-up sync
    last_synced_uid = sync_new_uids(
        &mut session,
        pool,
        events_tx,
        mailbox_id,
        folder_id,
        server_uidvalidity,
        last_synced_uid,
        lease_fence,
        worker_id,
    )
    .await?;

    // Enter IDLE loop
    loop {
        let mut idle = session.idle();
        idle.init().await.context("IMAP IDLE init failed")?;
        if let Some((idx, tr)) = bench {
            tr.mark_idle(*idx, true);
        } else {
            if let Some((ref ls, _)) = lease_ctx {
                ls.set_status("owner_idle");
            }
            info!("IMAP entered IDLE for INBOX (tls={})", cfg.use_tls);
        }

        let (wait_fut, _stop) = idle.wait_with_timeout(Duration::from_secs(20 * 60));
        let idle_result = if let Some(ref mut lost_rx) = lease_lost_rx {
            tokio::select! {
                r = wait_fut => r,
                _ = lost_rx.changed() => {
                    anyhow::bail!("mailbox lease lost during IDLE; closing IMAP session");
                }
            }
        } else {
            wait_fut.await
        };
        if let Some((idx, tr)) = bench {
            tr.mark_idle(*idx, false);
        }
        session = tokio::time::timeout(Duration::from_secs(5), idle.done())
            .await
            .context("IMAP IDLE done timed out")?
            .context("IMAP IDLE done failed")?;

        match idle_result {
            Ok(_) => {
                last_synced_uid = sync_new_uids(
                    &mut session,
                    pool,
                    events_tx,
                    mailbox_id,
                    folder_id,
                    server_uidvalidity,
                    last_synced_uid,
                    lease_fence,
                    worker_id,
                )
                .await?;
            }
            Err(err) => {
                return Err(anyhow::anyhow!("IMAP IDLE wait error: {err}"));
            }
        }
    }
}

/// Verifies inside an active transaction that this worker still owns the mailbox lease generation.
async fn assert_lease_in_tx(
    tx: &mut sqlx::Transaction<'_, sqlx::Postgres>,
    mailbox_id: i64,
    lease_fence: Option<(&str, i64)>,
) -> Result<()> {
    if let Some((owner, gen)) = lease_fence {
        let fence = sqlx::query(
            "UPDATE mailboxes SET lease_expires_at = lease_expires_at WHERE id = $1 AND lease_owner = $2 AND lease_generation = $3",
        )
        .bind(mailbox_id)
        .bind(owner)
        .bind(gen)
        .execute(&mut **tx)
        .await?;
        if fence.rows_affected() == 0 {
            anyhow::bail!("stale mailbox lease (owner={owner}, gen={gen}); refusing DB write");
        }
    }
    Ok(())
}

/// Publishes a minimal cross-process mailbox change signal inside the active transaction.
async fn notify_mailbox_event_in_tx(
    tx: &mut sqlx::Transaction<'_, sqlx::Postgres>,
    mailbox_id: i64,
    folder_id: i64,
    origin_worker_id: &str,
) -> Result<()> {
    let payload = format!("{mailbox_id}:{folder_id}:{origin_worker_id}");
    sqlx::query("SELECT pg_notify('ferrum_mailbox_events', $1)")
        .bind(payload)
        .execute(&mut **tx)
        .await?;
    Ok(())
}

/// Listens on PostgreSQL `ferrum_mailbox_events` and forwards foreign commits as SSE resync.
async fn run_pg_mailbox_listener(
    database_url: String,
    events_tx: broadcast::Sender<ServerEvent>,
    mailbox_id: i64,
    folder_id: i64,
    worker_id: String,
    lease: Option<Arc<LeaseState>>,
) {
    let app_name = format!("ferrum-listen-{worker_id}");
    let mut is_reconnect = false;
    loop {
        if is_reconnect {
            if let Some(ref ls) = lease {
                if ls.hold_listener_reconnect.load(Ordering::Relaxed) {
                    ls.waiting_listener_reconnect.store(true, Ordering::Relaxed);
                    while ls.hold_listener_reconnect.load(Ordering::Relaxed) {
                        ls.listener_reconnect_gate.notified().await;
                    }
                    ls.waiting_listener_reconnect
                        .store(false, Ordering::Relaxed);
                }
            }
        }
        let opts = match PgConnectOptions::from_str(&database_url) {
            Ok(o) => o.application_name(&app_name),
            Err(err) => {
                error!("Invalid DATABASE_URL for PgListener: {err:#}");
                return;
            }
        };
        let listen_pool = match PgPoolOptions::new()
            .max_connections(1)
            .connect_with(opts)
            .await
        {
            Ok(p) => p,
            Err(err) => {
                warn!("PgListener pool connect failed ({app_name}): {err:#}; retrying in 250ms");
                tokio::time::sleep(Duration::from_millis(250)).await;
                continue;
            }
        };
        let mut listener = match PgListener::connect_with(&listen_pool).await {
            Ok(l) => l,
            Err(err) => {
                warn!("PgListener connect failed ({app_name}): {err:#}; retrying in 250ms");
                tokio::time::sleep(Duration::from_millis(250)).await;
                continue;
            }
        };
        listener.eager_reconnect(false);
        if let Err(err) = listener.listen("ferrum_mailbox_events").await {
            warn!("PgListener LISTEN failed ({app_name}): {err:#}; retrying in 250ms");
            tokio::time::sleep(Duration::from_millis(250)).await;
            continue;
        }
        if let Some(ref ls) = lease {
            ls.listener_subscribed.store(true, Ordering::Relaxed);
            if is_reconnect {
                ls.listener_reconnect_count.fetch_add(1, Ordering::Relaxed);
            }
        }
        info!("PgListener subscribed to ferrum_mailbox_events as {app_name} (reconnect={is_reconnect})");
        if is_reconnect {
            let _ = events_tx.send(ServerEvent::Resync {
                reason: "pg_listener_reconnected",
                uidvalidity: None,
            });
        }

        loop {
            match listener.try_recv().await {
                Ok(Some(notif)) => {
                    let mut parts = notif.payload().splitn(3, ':');
                    let m_id = parts.next().and_then(|s| s.parse::<i64>().ok());
                    let f_id = parts.next().and_then(|s| s.parse::<i64>().ok());
                    let origin = parts.next().unwrap_or("");
                    if m_id == Some(mailbox_id) && f_id == Some(folder_id) && origin != worker_id {
                        let _ = events_tx.send(ServerEvent::Resync {
                            reason: "cross_process_sync",
                            uidvalidity: None,
                        });
                    }
                }
                Ok(None) => {
                    warn!("PgListener connection closed ({app_name}); reconnecting");
                    if let Some(ref ls) = lease {
                        ls.listener_subscribed.store(false, Ordering::Relaxed);
                    }
                    is_reconnect = true;
                    break;
                }
                Err(err) => {
                    warn!("PgListener recv error ({app_name}): {err:#}; reconnecting");
                    if let Some(ref ls) = lease {
                        ls.listener_subscribed.store(false, Ordering::Relaxed);
                    }
                    is_reconnect = true;
                    break;
                }
            }
        }
        drop(listener);
        listen_pool.close().await;
        tokio::time::sleep(Duration::from_millis(250)).await;
    }
}

async fn reconcile_uidvalidity(
    pool: &PgPool,
    mailbox_id: i64,
    folder_id: i64,
    server_uidvalidity: i64,
    lease_fence: Option<(&str, i64)>,
    origin_worker_id: &str,
) -> Result<(i64, bool)> {
    let mut tx = pool.begin().await?;
    assert_lease_in_tx(&mut tx, mailbox_id, lease_fence).await?;

    let (db_uidvalidity, last_synced_uid): (i64, i64) =
        sqlx::query_as("SELECT uidvalidity, last_synced_uid FROM folders WHERE id = $1 FOR UPDATE")
            .bind(folder_id)
            .fetch_one(&mut *tx)
            .await?;

    if db_uidvalidity == 0 || db_uidvalidity != server_uidvalidity {
        let changed = db_uidvalidity != 0 && db_uidvalidity != server_uidvalidity;
        if changed {
            warn!(
                "INBOX UIDVALIDITY changed from {} to {}; resetting last_synced_uid",
                db_uidvalidity, server_uidvalidity
            );
        }
        sqlx::query(
            "UPDATE folders SET uidvalidity = $1, last_synced_uid = 0, updated_at = now() WHERE id = $2",
        )
        .bind(server_uidvalidity)
        .bind(folder_id)
        .execute(&mut *tx)
        .await?;
        if changed {
            notify_mailbox_event_in_tx(&mut tx, mailbox_id, folder_id, origin_worker_id).await?;
        }
        tx.commit().await?;
        Ok((0, changed))
    } else {
        tx.commit().await?;
        Ok((last_synced_uid, false))
    }
}

#[allow(clippy::too_many_arguments)]
async fn sync_new_uids<S>(
    session: &mut async_imap::Session<S>,
    pool: &PgPool,
    events_tx: &broadcast::Sender<ServerEvent>,
    mailbox_id: i64,
    folder_id: i64,
    uidvalidity: i64,
    mut last_synced_uid: i64,
    lease_fence: Option<(&str, i64)>,
    origin_worker_id: &str,
) -> Result<i64>
where
    S: tokio::io::AsyncRead + tokio::io::AsyncWrite + Unpin + Send + std::fmt::Debug,
{
    let start_uid = (last_synced_uid + 1).max(1);
    let search_query = format!("UID {start_uid}:*");
    let uids_set = session
        .uid_search(&search_query)
        .await
        .context("IMAP UID SEARCH failed")?;

    let mut uids: Vec<u32> = uids_set
        .into_iter()
        .filter(|&uid| (uid as i64) > last_synced_uid)
        .collect();
    uids.sort_unstable();

    if uids.is_empty() {
        return Ok(last_synced_uid);
    }

    const IMAP_FETCH_CHUNK_SIZE: usize = 250;

    for chunk in uids.chunks(IMAP_FETCH_CHUNK_SIZE) {
        let uid_list = chunk
            .iter()
            .map(|u| u.to_string())
            .collect::<Vec<_>>()
            .join(",");

        let mut fetches = session
            .uid_fetch(&uid_list, "(UID RFC822.HEADER)")
            .await
            .context("IMAP UID FETCH failed")?;

        let mut fetched_items: Vec<(i64, Vec<u8>)> = Vec::with_capacity(chunk.len());
        while let Some(msg) = fetches.next().await {
            let msg = msg.context("IMAP fetch stream error")?;
            if let Some(uid) = msg.uid {
                if let Some(hdr) = msg.header() {
                    fetched_items.push((uid as i64, hdr.to_vec()));
                }
            }
        }
        drop(fetches);

        if fetched_items.is_empty() {
            continue;
        }

        fetched_items.sort_by_key(|(uid, _)| *uid);

        let mut chunk_uids: Vec<i64> = Vec::with_capacity(fetched_items.len());
        let mut chunk_message_ids: Vec<Option<String>> = Vec::with_capacity(fetched_items.len());
        let mut chunk_subjects: Vec<String> = Vec::with_capacity(fetched_items.len());
        let mut chunk_froms: Vec<String> = Vec::with_capacity(fetched_items.len());
        let mut chunk_dates: Vec<DateTime<Utc>> = Vec::with_capacity(fetched_items.len());

        for (uid, header_bytes) in &fetched_items {
            let parsed = parse_headers(header_bytes);
            chunk_uids.push(*uid);
            chunk_message_ids.push(parsed.message_id);
            chunk_subjects.push(parsed.subject);
            chunk_froms.push(parsed.from_addr);
            chunk_dates.push(parsed.received_at);
        }

        let max_chunk_uid = *chunk_uids.last().unwrap_or(&last_synced_uid);

        let mut tx = pool.begin().await?;
        if let Err(err) = assert_lease_in_tx(&mut tx, mailbox_id, lease_fence).await {
            tx.rollback().await?;
            return Err(err);
        }
        let inserted: Vec<MessageDto> = sqlx::query_as(
            r#"
            INSERT INTO messages (mailbox_id, folder_id, uidvalidity, uid, message_id, subject, from_addr, received_at)
            SELECT $1, $2, $3, u.uid, u.message_id, u.subject, u.from_addr, u.received_at
            FROM UNNEST($4::bigint[], $5::text[], $6::text[], $7::text[], $8::timestamptz[])
                AS u(uid, message_id, subject, from_addr, received_at)
            ON CONFLICT (folder_id, uidvalidity, uid) DO NOTHING
            RETURNING id, uidvalidity, uid, message_id, subject, from_addr, received_at
            "#,
        )
        .bind(mailbox_id)
        .bind(folder_id)
        .bind(uidvalidity)
        .bind(&chunk_uids)
        .bind(&chunk_message_ids)
        .bind(&chunk_subjects)
        .bind(&chunk_froms)
        .bind(&chunk_dates)
        .fetch_all(&mut *tx)
        .await?;

        if max_chunk_uid > last_synced_uid {
            sqlx::query(
                "UPDATE folders SET last_synced_uid = GREATEST(last_synced_uid, $1), updated_at = now() WHERE id = $2",
            )
            .bind(max_chunk_uid)
            .bind(folder_id)
            .execute(&mut *tx)
            .await?;
        }

        if !inserted.is_empty() || max_chunk_uid > last_synced_uid {
            notify_mailbox_event_in_tx(&mut tx, mailbox_id, folder_id, origin_worker_id).await?;
        }

        tx.commit().await?;
        if max_chunk_uid > last_synced_uid {
            last_synced_uid = max_chunk_uid;
        }

        if inserted.len() == 1 {
            let dto = &inserted[0];
            info!(
                "Committed message id={} uid={} uidvalidity={}",
                dto.id, dto.uid, dto.uidvalidity
            );
        } else if !inserted.is_empty() {
            info!(
                "Committed message batch count={} max_uid={} uidvalidity={}",
                inserted.len(),
                max_chunk_uid,
                uidvalidity
            );
        }

        for dto in inserted {
            let _ = events_tx.send(ServerEvent::NewMessage(dto));
        }
    }

    Ok(last_synced_uid)
}

struct ParsedHeaders {
    message_id: Option<String>,
    subject: String,
    from_addr: String,
    received_at: DateTime<Utc>,
}

fn parse_headers(raw: &[u8]) -> ParsedHeaders {
    let parser = MessageParser::default();
    if let Some(msg) = parser.parse(raw) {
        let subject = msg
            .subject()
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .unwrap_or("(без темы)")
            .to_string();

        let from_addr = format_from(msg.from());
        let message_id = msg.message_id().map(|s| s.to_string());
        let received_at = msg
            .date()
            .and_then(|d| DateTime::from_timestamp(d.to_timestamp(), 0))
            .unwrap_or_else(Utc::now);

        ParsedHeaders {
            message_id,
            subject,
            from_addr,
            received_at,
        }
    } else {
        ParsedHeaders {
            message_id: None,
            subject: "(ошибка разбора заголовков)".to_string(),
            from_addr: "(неизвестно)".to_string(),
            received_at: Utc::now(),
        }
    }
}

fn format_from(from: Option<&Address>) -> String {
    let Some(addr) = from else {
        return "(неизвестно)".to_string();
    };
    let list: Vec<String> = addr.iter().map(format_single_addr).collect();
    if list.is_empty() {
        "(неизвестно)".to_string()
    } else {
        list.join(", ")
    }
}

fn format_single_addr(a: &Addr) -> String {
    match (&a.name, &a.address) {
        (Some(name), Some(email)) => format!("{} <{}>", name.trim(), email.trim()),
        (None, Some(email)) => email.trim().to_string(),
        (Some(name), None) => name.trim().to_string(),
        (None, None) => "(неизвестно)".to_string(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashMap;

    fn cfg_from(pairs: &[(&str, &str)]) -> Result<ImapConfig> {
        let map: HashMap<String, String> = pairs
            .iter()
            .map(|(k, v)| ((*k).to_string(), (*v).to_string()))
            .collect();
        ImapConfig::from_lookup(|k| map.get(k).cloned(), false)
    }

    #[test]
    fn parses_standard_headers() {
        let raw = b"From: Alice <alice@example.com>\r\nSubject: Hello W0\r\nMessage-ID: <m1@example.com>\r\nDate: Sat, 05 Dec 2026 07:00:00 +0000\r\n\r\n";
        let parsed = parse_headers(raw);
        assert_eq!(parsed.subject, "Hello W0");
        assert_eq!(parsed.from_addr, "Alice <alice@example.com>");
        assert_eq!(parsed.message_id.as_deref(), Some("m1@example.com"));
    }

    #[test]
    fn handles_missing_headers_gracefully() {
        let parsed = parse_headers(b"X-Custom: 1\r\n\r\n");
        assert_eq!(parsed.subject, "(без темы)");
        assert_eq!(parsed.from_addr, "(неизвестно)");
        assert!(parsed.message_id.is_none());
    }

    #[test]
    fn config_local_defaults() {
        let cfg = cfg_from(&[]).unwrap();
        assert_eq!(cfg.host, "127.0.0.1");
        assert_eq!(cfg.port, 1143);
        assert!(!cfg.use_tls);
        assert_eq!(cfg.user, "test@postern.local");
    }

    #[test]
    fn config_external_defaults_to_tls_993() {
        let cfg = cfg_from(&[
            ("IMAP_HOST", "imap.example.test"),
            ("IMAP_USER", "user@example.test"),
            ("IMAP_PASS", "synth-pass"),
        ])
        .unwrap();
        assert!(cfg.use_tls);
        assert_eq!(cfg.port, 993);
    }

    #[test]
    fn config_rejects_imap_tls_typo() {
        let err = cfg_from(&[("IMAP_TLS", "treu"), ("IMAP_PASS", "my-secret-pw")]).unwrap_err();
        let msg = err.to_string();
        assert!(msg.contains("IMAP_TLS"), "unexpected error: {msg}");
        assert!(!msg.contains("my-secret-pw"));
    }

    #[test]
    fn config_rejects_invalid_imap_port() {
        for bad in ["abc", "0", "70000"] {
            let err = cfg_from(&[("IMAP_PORT", bad)]).unwrap_err();
            assert!(
                err.to_string().contains("IMAP_PORT"),
                "expected IMAP_PORT in error for {bad}: {err}"
            );
        }
    }

    #[test]
    fn config_rejects_plain_imap_for_external_host() {
        let err = cfg_from(&[
            ("IMAP_HOST", "imap.example.test"),
            ("IMAP_TLS", "false"),
            ("IMAP_USER", "u@example.test"),
            ("IMAP_PASS", "p"),
        ])
        .unwrap_err();
        assert!(err.to_string().contains("IMAP_TLS=false"));
    }

    #[test]
    fn config_rejects_capacity_bench_for_external_host() {
        let mut map = HashMap::new();
        map.insert("IMAP_HOST".to_string(), "imap.example.test".to_string());
        let err = ImapConfig::from_lookup(|k| map.get(k).cloned(), true).unwrap_err();
        assert!(err.to_string().contains("CAPACITY_BENCH=1"));
    }

    #[test]
    fn config_requires_external_credentials_without_leaking_password() {
        let err_user = cfg_from(&[("IMAP_HOST", "imap.example.test")]).unwrap_err();
        assert!(err_user.to_string().contains("IMAP_USER"));

        let err_pass = cfg_from(&[
            ("IMAP_HOST", "imap.example.test"),
            ("IMAP_USER", "u@example.test"),
        ])
        .unwrap_err();
        assert!(err_pass.to_string().contains("IMAP_PASS"));

        let cfg = cfg_from(&[
            ("IMAP_HOST", "imap.example.test"),
            ("IMAP_USER", "u@example.test"),
            ("IMAP_PASS", "super-secret-value"),
        ])
        .unwrap();
        let dbg = format!("{cfg:?}");
        assert!(!dbg.contains("super-secret-value"));
    }
}
