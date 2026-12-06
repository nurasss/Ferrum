use std::{
    collections::{HashMap, HashSet},
    env,
    sync::{
        atomic::{AtomicUsize, Ordering},
        Arc, Mutex,
    },
    time::Instant,
};

use anyhow::Result;
use axum::{
    extract::State,
    http::StatusCode,
    response::IntoResponse,
    routing::{get, post},
    Json, Router,
};
use serde::{Deserialize, Serialize};
use tokio::{
    io::{AsyncBufReadExt, AsyncWriteExt, BufReader},
    net::{TcpListener, TcpStream},
    sync::mpsc,
};
use tracing::{error, info};

#[derive(Clone)]
struct StoredMsg {
    uid: u32,
    header_bytes: Vec<u8>,
}

struct MailboxData {
    uidvalidity: u32,
    next_uid: u32,
    messages: Vec<StoredMsg>,
}

enum SessionSignal {
    Exists(usize),
    Drop,
}

struct ServerState {
    epoch: Instant,
    active_sessions: AtomicUsize,
    max_concurrent_sessions: AtomicUsize,
    total_logins: AtomicUsize,
    total_disconnects: AtomicUsize,
    in_idle_users: Mutex<HashSet<String>>,
    per_user_sessions: Mutex<HashMap<String, usize>>,
    per_user_max_sessions: Mutex<HashMap<String, usize>>,
    per_user_overlap_ns: Mutex<HashMap<String, u128>>,
    per_user_overlap_start: Mutex<HashMap<String, Instant>>,
    session_events: Mutex<Vec<SessionEvent>>,
    session_senders: Mutex<HashMap<String, Vec<mpsc::UnboundedSender<SessionSignal>>>>,
    mailboxes: Mutex<HashMap<String, MailboxData>>,
    base_uidvalidity: u32,
}

#[derive(Clone, Serialize)]
struct SessionEvent {
    user: String,
    event: String,
    t_ms: f64,
}

impl ServerState {
    fn new(base_uidvalidity: u32) -> Self {
        Self {
            epoch: Instant::now(),
            active_sessions: AtomicUsize::new(0),
            max_concurrent_sessions: AtomicUsize::new(0),
            total_logins: AtomicUsize::new(0),
            total_disconnects: AtomicUsize::new(0),
            in_idle_users: Mutex::new(HashSet::new()),
            per_user_sessions: Mutex::new(HashMap::new()),
            per_user_max_sessions: Mutex::new(HashMap::new()),
            per_user_overlap_ns: Mutex::new(HashMap::new()),
            per_user_overlap_start: Mutex::new(HashMap::new()),
            session_events: Mutex::new(Vec::new()),
            session_senders: Mutex::new(HashMap::new()),
            mailboxes: Mutex::new(HashMap::new()),
            base_uidvalidity,
        }
    }

    fn ensure_mailbox(&self, user: &str) -> (u32, u32, usize) {
        let mut guard = self.mailboxes.lock().unwrap();
        let mbox = guard
            .entry(user.to_string())
            .or_insert_with(|| MailboxData {
                uidvalidity: self.base_uidvalidity,
                next_uid: 1,
                messages: Vec::new(),
            });
        (mbox.uidvalidity, mbox.next_uid, mbox.messages.len())
    }
}

#[derive(Serialize)]
struct StatusResponse {
    active_sessions: usize,
    max_concurrent_sessions: usize,
    total_logins: usize,
    total_disconnects: usize,
    in_idle_count: usize,
    in_idle_sample: Vec<String>,
    per_user_sessions: HashMap<String, usize>,
    per_user_max_sessions: HashMap<String, usize>,
    per_user_overlap_ms: HashMap<String, f64>,
    session_events: Vec<SessionEvent>,
}

#[derive(Deserialize)]
struct RecreateMailboxRequest {
    user: String,
    uidvalidity: u32,
}

#[derive(Serialize)]
struct RecreateMailboxResponse {
    user: String,
    uidvalidity: u32,
}

#[derive(Deserialize)]
struct DeliverRequest {
    user: String,
    subject: String,
    from: String,
    message_id: String,
}

#[derive(Serialize)]
struct DeliverResponse {
    uid: u32,
    exists: usize,
    notified_sessions: usize,
}

#[derive(Deserialize)]
struct DropRequest {
    users: Vec<String>,
}

#[derive(Serialize)]
struct DropResponse {
    dropped_sessions: usize,
}

#[derive(Serialize)]
struct CheckIdleResponse {
    in_idle: Vec<String>,
    missing: Vec<String>,
}

#[tokio::main]
async fn main() -> Result<()> {
    tracing_subscriber::fmt()
        .with_env_filter(
            env::var("RUST_LOG").unwrap_or_else(|_| "imap_bench_server=info".to_string()),
        )
        .init();

    let imap_bind = env::var("BENCH_IMAP_BIND").unwrap_or_else(|_| "127.0.0.1:12143".to_string());
    let http_bind = env::var("BENCH_HTTP_BIND").unwrap_or_else(|_| "127.0.0.1:12180".to_string());

    let state = Arc::new(ServerState::new(1796456000));

    let imap_listener = TcpListener::bind(&imap_bind).await?;
    info!("IMAP bench server listening on {imap_bind}");

    let imap_state = Arc::clone(&state);
    tokio::spawn(async move {
        loop {
            match imap_listener.accept().await {
                Ok((stream, _)) => {
                    let st = Arc::clone(&imap_state);
                    tokio::spawn(async move {
                        if let Err(err) = handle_imap_conn(stream, st).await {
                            error!("IMAP session error: {err:#}");
                        }
                    });
                }
                Err(err) => {
                    error!("IMAP accept error: {err:?}");
                }
            }
        }
    });

    let app = Router::new()
        .route("/status", get(status_handler))
        .route("/deliver", post(deliver_handler))
        .route("/drop", post(drop_handler))
        .route("/check_idle", post(check_idle_handler))
        .route("/reset_metrics", post(reset_metrics_handler))
        .route("/recreate_mailbox", post(recreate_mailbox_handler))
        .with_state(state);

    let http_listener = TcpListener::bind(&http_bind).await?;
    info!("IMAP bench control HTTP listening on http://{http_bind}");
    axum::serve(http_listener, app).await?;
    Ok(())
}

async fn status_handler(State(state): State<Arc<ServerState>>) -> Json<StatusResponse> {
    let active = state.active_sessions.load(Ordering::Relaxed);
    let max_concurrent = state.max_concurrent_sessions.load(Ordering::Relaxed);
    let total_logins = state.total_logins.load(Ordering::Relaxed);
    let total_disconnects = state.total_disconnects.load(Ordering::Relaxed);
    let idle_guard = state.in_idle_users.lock().unwrap();
    let count = idle_guard.len();
    let mut sample: Vec<String> = idle_guard.iter().take(5).cloned().collect();
    sample.sort();
    let per_user_sessions = state.per_user_sessions.lock().unwrap().clone();
    let per_user_max_sessions = state.per_user_max_sessions.lock().unwrap().clone();
    let mut per_user_overlap_ms: HashMap<String, f64> = HashMap::new();
    {
        let ns_map = state.per_user_overlap_ns.lock().unwrap();
        let start_map = state.per_user_overlap_start.lock().unwrap();
        let now = Instant::now();
        for (u, ns) in ns_map.iter() {
            let mut total = *ns;
            if let Some(st) = start_map.get(u) {
                total += now.duration_since(*st).as_nanos();
            }
            per_user_overlap_ms.insert(u.clone(), (total as f64) / 1_000_000.0);
        }
        for (u, st) in start_map.iter() {
            per_user_overlap_ms
                .entry(u.clone())
                .or_insert_with(|| (now.duration_since(*st).as_nanos() as f64) / 1_000_000.0);
        }
    }
    let session_events = state.session_events.lock().unwrap().clone();
    Json(StatusResponse {
        active_sessions: active,
        max_concurrent_sessions: max_concurrent,
        total_logins,
        total_disconnects,
        in_idle_count: count,
        in_idle_sample: sample,
        per_user_sessions,
        per_user_max_sessions,
        per_user_overlap_ms,
        session_events,
    })
}

async fn reset_metrics_handler(State(state): State<Arc<ServerState>>) -> StatusCode {
    let active = state.active_sessions.load(Ordering::Relaxed);
    state
        .max_concurrent_sessions
        .store(active, Ordering::Relaxed);
    state.total_logins.store(0, Ordering::Relaxed);
    state.total_disconnects.store(0, Ordering::Relaxed);
    let current = state.per_user_sessions.lock().unwrap().clone();
    *state.per_user_max_sessions.lock().unwrap() = current.clone();
    state.per_user_overlap_ns.lock().unwrap().clear();
    {
        let mut starts = state.per_user_overlap_start.lock().unwrap();
        starts.clear();
        let now = Instant::now();
        for (u, cnt) in current {
            if cnt >= 2 {
                starts.insert(u, now);
            }
        }
    }
    state.session_events.lock().unwrap().clear();
    StatusCode::OK
}

async fn recreate_mailbox_handler(
    State(state): State<Arc<ServerState>>,
    Json(req): Json<RecreateMailboxRequest>,
) -> Json<RecreateMailboxResponse> {
    let mut guard = state.mailboxes.lock().unwrap();
    guard.insert(
        req.user.clone(),
        MailboxData {
            uidvalidity: req.uidvalidity,
            next_uid: 1,
            messages: Vec::new(),
        },
    );
    Json(RecreateMailboxResponse {
        user: req.user,
        uidvalidity: req.uidvalidity,
    })
}

async fn deliver_handler(
    State(state): State<Arc<ServerState>>,
    Json(req): Json<DeliverRequest>,
) -> impl IntoResponse {
    let raw_hdr = format!(
        "From: {}\r\nTo: {}\r\nSubject: {}\r\nMessage-ID: <{}>\r\nDate: Sat, 05 Dec 2026 07:00:00 +0000\r\n\r\n",
        req.from, req.user, req.subject, req.message_id
    )
    .into_bytes();

    let (uid, exists) = {
        let mut guard = state.mailboxes.lock().unwrap();
        let mbox = guard
            .entry(req.user.clone())
            .or_insert_with(|| MailboxData {
                uidvalidity: state.base_uidvalidity,
                next_uid: 1,
                messages: Vec::new(),
            });
        let uid = mbox.next_uid;
        mbox.next_uid += 1;
        mbox.messages.push(StoredMsg {
            uid,
            header_bytes: raw_hdr,
        });
        (uid, mbox.messages.len())
    };

    let mut notified = 0usize;
    {
        let senders = state.session_senders.lock().unwrap();
        if let Some(list) = senders.get(&req.user) {
            for tx in list {
                if tx.send(SessionSignal::Exists(exists)).is_ok() {
                    notified += 1;
                }
            }
        }
    }

    (
        StatusCode::OK,
        Json(DeliverResponse {
            uid,
            exists,
            notified_sessions: notified,
        }),
    )
}

async fn drop_handler(
    State(state): State<Arc<ServerState>>,
    Json(req): Json<DropRequest>,
) -> Json<DropResponse> {
    let mut dropped = 0usize;
    let senders = state.session_senders.lock().unwrap();
    for user in &req.users {
        if let Some(list) = senders.get(user) {
            for tx in list {
                if tx.send(SessionSignal::Drop).is_ok() {
                    dropped += 1;
                }
            }
        }
    }
    Json(DropResponse {
        dropped_sessions: dropped,
    })
}

async fn check_idle_handler(
    State(state): State<Arc<ServerState>>,
    Json(req): Json<DropRequest>,
) -> Json<CheckIdleResponse> {
    let idle_guard = state.in_idle_users.lock().unwrap();
    let mut in_idle = Vec::new();
    let mut missing = Vec::new();
    for u in req.users {
        if idle_guard.contains(&u) {
            in_idle.push(u);
        } else {
            missing.push(u);
        }
    }
    Json(CheckIdleResponse { in_idle, missing })
}

async fn handle_imap_conn(stream: TcpStream, state: Arc<ServerState>) -> Result<()> {
    let cur = state.active_sessions.fetch_add(1, Ordering::Relaxed) + 1;
    state
        .max_concurrent_sessions
        .fetch_max(cur, Ordering::Relaxed);
    let mut _guard = SessionCleanup {
        state: Arc::clone(&state),
        user: None,
        sender_id: None,
    };

    let (read_half, mut write_half) = stream.into_split();
    let mut reader = BufReader::new(read_half);

    write_half
        .write_all(b"* OK [CAPABILITY IMAP4rev1 IDLE UIDPLUS] Ferrum Bench IMAP ready\r\n")
        .await?;
    write_half.flush().await?;

    let (tx, mut rx) = mpsc::unbounded_channel::<SessionSignal>();
    let mut current_user: Option<String> = None;
    let mut line = String::new();

    loop {
        line.clear();
        let n = reader.read_line(&mut line).await?;
        if n == 0 {
            break;
        }
        let trimmed = line.trim_end_matches(['\r', '\n']);
        if trimmed.is_empty() {
            continue;
        }

        let mut parts = trimmed.splitn(3, ' ');
        let tag = parts.next().unwrap_or("*").to_string();
        let cmd = parts.next().unwrap_or("").to_ascii_uppercase();
        let rest = parts.next().unwrap_or("").to_string();

        match cmd.as_str() {
            "CAPABILITY" => {
                write_half
                    .write_all(
                        format!("* CAPABILITY IMAP4rev1 IDLE UIDPLUS\r\n{tag} OK Capability completed\r\n").as_bytes(),
                    )
                    .await?;
            }
            "LOGIN" => {
                let user = parse_first_arg(&rest);
                current_user = Some(user.clone());
                _guard.user = Some(user.clone());
                state.total_logins.fetch_add(1, Ordering::Relaxed);
                {
                    let now = Instant::now();
                    let t_ms = (now.duration_since(state.epoch).as_nanos() as f64) / 1_000_000.0;
                    let mut per = state.per_user_sessions.lock().unwrap();
                    let cnt = per.entry(user.clone()).or_insert(0);
                    *cnt += 1;
                    if *cnt == 2 {
                        state
                            .per_user_overlap_start
                            .lock()
                            .unwrap()
                            .entry(user.clone())
                            .or_insert(now);
                    }
                    let mut pmax = state.per_user_max_sessions.lock().unwrap();
                    let m = pmax.entry(user.clone()).or_insert(0);
                    if *cnt > *m {
                        *m = *cnt;
                    }
                    state.session_events.lock().unwrap().push(SessionEvent {
                        user: user.clone(),
                        event: "login".to_string(),
                        t_ms,
                    });
                }
                {
                    let mut senders = state.session_senders.lock().unwrap();
                    senders.entry(user).or_default().push(tx.clone());
                }
                write_half
                    .write_all(
                        format!("{tag} OK [CAPABILITY IMAP4rev1 IDLE UIDPLUS] Logged in\r\n")
                            .as_bytes(),
                    )
                    .await?;
            }
            "SELECT" => {
                let user = current_user.as_deref().unwrap_or("unknown");
                let (uidvalidity, next_uid, exists) = state.ensure_mailbox(user);
                let resp = format!(
                    "* {exists} EXISTS\r\n\
                     * 0 RECENT\r\n\
                     * OK [UIDVALIDITY {uidvalidity}]\r\n\
                     * OK [UIDNEXT {next_uid}]\r\n\
                     * FLAGS (\\Seen \\Answered \\Flagged \\Deleted \\Draft)\r\n\
                     {tag} OK [READ-WRITE] Select completed\r\n"
                );
                write_half.write_all(resp.as_bytes()).await?;
            }
            "UID" => {
                let user = current_user.as_deref().unwrap_or("unknown");
                let mut sub = rest.splitn(2, ' ');
                let subcmd = sub.next().unwrap_or("").to_ascii_uppercase();
                let subargs = sub.next().unwrap_or("");

                if subcmd == "SEARCH" {
                    let start_uid = parse_search_start_uid(subargs);
                    let matching: Vec<String> = {
                        let guard = state.mailboxes.lock().unwrap();
                        guard
                            .get(user)
                            .map(|m| {
                                m.messages
                                    .iter()
                                    .filter(|msg| msg.uid >= start_uid)
                                    .map(|msg| msg.uid.to_string())
                                    .collect()
                            })
                            .unwrap_or_default()
                    };
                    let search_line = if matching.is_empty() {
                        "* SEARCH\r\n".to_string()
                    } else {
                        format!("* SEARCH {}\r\n", matching.join(" "))
                    };
                    write_half
                        .write_all(format!("{search_line}{tag} OK Search completed\r\n").as_bytes())
                        .await?;
                } else if subcmd == "FETCH" {
                    let uid_spec = subargs.split_whitespace().next().unwrap_or("");
                    let wanted = parse_uid_set(uid_spec);
                    let items: Vec<(usize, StoredMsg)> = {
                        let guard = state.mailboxes.lock().unwrap();
                        guard
                            .get(user)
                            .map(|m| {
                                m.messages
                                    .iter()
                                    .enumerate()
                                    .filter(|(_, msg)| wanted.contains(&msg.uid))
                                    .map(|(idx, msg)| (idx + 1, msg.clone()))
                                    .collect()
                            })
                            .unwrap_or_default()
                    };
                    for (seq, msg) in items {
                        let hdr_len = msg.header_bytes.len();
                        let prefix = format!(
                            "* {seq} FETCH (UID {} RFC822.HEADER {{{hdr_len}}}\r\n",
                            msg.uid
                        );
                        write_half.write_all(prefix.as_bytes()).await?;
                        write_half.write_all(&msg.header_bytes).await?;
                        write_half.write_all(b")\r\n").await?;
                    }
                    write_half
                        .write_all(format!("{tag} OK Fetch completed\r\n").as_bytes())
                        .await?;
                } else {
                    write_half
                        .write_all(format!("{tag} BAD Unsupported UID subcommand\r\n").as_bytes())
                        .await?;
                }
            }
            "IDLE" => {
                if let Some(ref user) = current_user {
                    state.in_idle_users.lock().unwrap().insert(user.clone());
                }
                write_half.write_all(b"+ idling\r\n").await?;
                write_half.flush().await?;

                let mut dropped = false;
                loop {
                    line.clear();
                    tokio::select! {
                        res = reader.read_line(&mut line) => {
                            let n = res?;
                            if n == 0 {
                                dropped = true;
                                break;
                            }
                            if line.trim().eq_ignore_ascii_case("DONE") {
                                break;
                            }
                        }
                        sig = rx.recv() => {
                            match sig {
                                Some(SessionSignal::Exists(exists)) => {
                                    write_half.write_all(format!("* {exists} EXISTS\r\n").as_bytes()).await?;
                                    write_half.flush().await?;
                                }
                                Some(SessionSignal::Drop) | None => {
                                    dropped = true;
                                    break;
                                }
                            }
                        }
                    }
                }

                if let Some(ref user) = current_user {
                    state.in_idle_users.lock().unwrap().remove(user);
                }
                if dropped {
                    break;
                }
                write_half
                    .write_all(format!("{tag} OK Idle completed\r\n").as_bytes())
                    .await?;
            }
            "NOOP" => {
                write_half
                    .write_all(format!("{tag} OK Noop completed\r\n").as_bytes())
                    .await?;
            }
            "LOGOUT" => {
                write_half
                    .write_all(
                        format!("* BYE Logging out\r\n{tag} OK Logout completed\r\n").as_bytes(),
                    )
                    .await?;
                write_half.flush().await?;
                break;
            }
            _ => {
                write_half
                    .write_all(format!("{tag} OK Ignored\r\n").as_bytes())
                    .await?;
            }
        }
        write_half.flush().await?;
    }

    if let Some(ref user) = current_user {
        state.in_idle_users.lock().unwrap().remove(user);
        let mut senders = state.session_senders.lock().unwrap();
        if let Some(list) = senders.get_mut(user) {
            list.retain(|s| !s.is_closed());
            if list.is_empty() {
                senders.remove(user);
            }
        }
    }
    Ok(())
}

struct SessionCleanup {
    state: Arc<ServerState>,
    user: Option<String>,
    sender_id: Option<usize>,
}

impl Drop for SessionCleanup {
    fn drop(&mut self) {
        let _ = self.sender_id;
        if let Some(ref u) = self.user {
            let now = Instant::now();
            let t_ms = (now.duration_since(self.state.epoch).as_nanos() as f64) / 1_000_000.0;
            let mut per = self.state.per_user_sessions.lock().unwrap();
            if let Some(cnt) = per.get_mut(u) {
                *cnt = cnt.saturating_sub(1);
                if *cnt < 2 {
                    let mut starts = self.state.per_user_overlap_start.lock().unwrap();
                    if let Some(st) = starts.remove(u) {
                        let elapsed = now.duration_since(st).as_nanos();
                        *self
                            .state
                            .per_user_overlap_ns
                            .lock()
                            .unwrap()
                            .entry(u.clone())
                            .or_insert(0) += elapsed;
                    }
                }
            }
            self.state
                .session_events
                .lock()
                .unwrap()
                .push(SessionEvent {
                    user: u.clone(),
                    event: "disconnect".to_string(),
                    t_ms,
                });
        }
        self.state.total_disconnects.fetch_add(1, Ordering::Relaxed);
        self.state.active_sessions.fetch_sub(1, Ordering::Relaxed);
    }
}

fn parse_first_arg(rest: &str) -> String {
    let trimmed = rest.trim_start();
    if let Some(after_quote) = trimmed.strip_prefix('"') {
        if let Some(end) = after_quote.find('"') {
            return after_quote[..end].to_string();
        }
    }
    trimmed
        .split_whitespace()
        .next()
        .unwrap_or("")
        .trim_matches('"')
        .to_string()
}

fn parse_search_start_uid(subargs: &str) -> u32 {
    for token in subargs.split_whitespace() {
        if let Some((left, _right)) = token.split_once(':') {
            if let Ok(n) = left.parse::<u32>() {
                return n;
            }
        }
    }
    1
}

fn parse_uid_set(spec: &str) -> HashSet<u32> {
    let mut set = HashSet::new();
    for part in spec.split(',') {
        if let Some((a, b)) = part.split_once(':') {
            if let (Ok(start), Ok(end)) = (a.parse::<u32>(), b.parse::<u32>()) {
                for u in start..=end {
                    set.insert(u);
                }
            }
        } else if let Ok(u) = part.parse::<u32>() {
            set.insert(u);
        }
    }
    set
}
