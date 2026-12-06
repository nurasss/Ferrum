use std::{
    collections::{BTreeSet, HashMap},
    env,
    time::{Duration, Instant},
};

use anyhow::{Context, Result};
use sqlx::{
    postgres::{PgConnectOptions, PgListener, PgPoolOptions},
    Connection, PgConnection, PgPool, Row,
};

const SCENARIO_DEADLINE: Duration = Duration::from_secs(10);

#[derive(Debug, Clone)]
struct ClaimedTask {
    id: i64,
    idempotency_key: String,
    attempts: i32,
    lease_generation: i64,
}

#[tokio::main]
async fn main() -> Result<()> {
    let db_url = env::var("ADR_W3_DATABASE_URL").unwrap_or_else(|_| {
        "postgres://postern:postern_dev_password@127.0.0.1:18432/postern_adr_w3".to_string()
    });

    let admin_pool = PgPoolOptions::new()
        .max_connections(5)
        .connect(&db_url)
        .await
        .context("failed to connect to isolated ADR-W3 PostgreSQL")?;

    setup_schema(&admin_pool).await?;

    let pool_a = PgPoolOptions::new()
        .max_connections(2)
        .connect(&db_url)
        .await?;
    let pool_b = PgPoolOptions::new()
        .max_connections(2)
        .connect(&db_url)
        .await?;

    // 1. Enqueue 100 operations + 20 idempotent repeats + 1 rolled-back op
    let (enqueued_total, dup_inserted, rollback_visible) =
        test_enqueue_idempotency_and_rollback(&admin_pool).await?;
    println!(
        "[1. Enqueue] total_rows={enqueued_total}, dup_inserted={dup_inserted}, rollback_visible={rollback_visible}"
    );
    assert_eq!(enqueued_total, 100);
    assert_eq!(dup_inserted, 0);
    assert!(!rollback_visible);

    // 2. Controlled overlap + concurrent FOR UPDATE SKIP LOCKED via claim_next_task
    let (overlap_a_key, overlap_b_key, counts_by_worker, done_count) =
        test_concurrent_skip_locked(&pool_a, &pool_b, &admin_pool).await?;
    println!(
        "[2. Concurrent SKIP LOCKED] overlap=(worker-A:{overlap_a_key}, worker-B:{overlap_b_key}), \
         done={done_count}, by_worker={counts_by_worker:?}"
    );
    assert_ne!(overlap_a_key, overlap_b_key);
    assert_eq!(done_count, 100);
    assert!(counts_by_worker.get("worker-A").copied().unwrap_or(0) > 0);
    assert!(counts_by_worker.get("worker-B").copied().unwrap_or(0) > 0);

    // 3a. Failure before commit (uncommitted claim): drop connection A, worker B completes via claim_next_task
    let (fail_a_owner, fail_a_attempts, fail_a_status, fail_a_effects) =
        test_failure_before_commit(&db_url, &pool_b, &admin_pool).await?;
    println!(
        "[3a. Failure before commit] key=op-fail-before-commit, status={fail_a_status}, \
         attempts={fail_a_attempts}, completed_by={fail_a_owner}, effects={fail_a_effects}"
    );
    assert_eq!(fail_a_status, "done");
    assert_eq!(fail_a_attempts, 1);
    assert_eq!(fail_a_owner, "worker-B");
    assert_eq!(fail_a_effects, 1);

    // 3b. Stale owner (fencing token) + failure after committed lease
    let stale_res = test_stale_owner_and_lease_reclaim(&pool_a, &pool_b, &admin_pool).await?;
    println!(
        "[3b. Stale owner] key=op-stale-owner-001, gen_a={}, gen_b={}, \
         stale_rows_while_b_active={}, stale_rows_after_b_done={}, final_owner={}, \
         attempts={}, effects={}, elapsed_ms={}",
        stale_res.gen_a,
        stale_res.gen_b,
        stale_res.stale_rows_while_b_active,
        stale_res.stale_rows_after_b_done,
        stale_res.final_owner,
        stale_res.attempts,
        stale_res.effects_count,
        stale_res.elapsed_ms
    );
    assert_eq!(stale_res.stale_rows_while_b_active, 0);
    assert_eq!(stale_res.stale_rows_after_b_done, 0);
    assert_eq!(stale_res.final_owner, "worker-B");
    assert_eq!(stale_res.attempts, 2);
    assert_eq!(stale_res.effects_count, 1);

    // 4. Transactional boundary: abort between effect insert and done update, then recover
    let tx_res = test_transactional_boundary(&pool_a, &pool_b, &admin_pool).await?;
    println!(
        "[4. Transactional boundary] key=op-tx-boundary-001, effects_after_rollback={}, \
         status_after_rollback={}, final_status={}, final_attempts={}, final_effects={}, elapsed_ms={}",
        tx_res.effects_after_rollback,
        tx_res.status_after_rollback,
        tx_res.final_status,
        tx_res.final_attempts,
        tx_res.final_effects,
        tx_res.elapsed_ms
    );
    assert_eq!(tx_res.effects_after_rollback, 0);
    assert_eq!(tx_res.status_after_rollback, "leased");
    assert_eq!(tx_res.final_status, "done");
    assert_eq!(tx_res.final_attempts, 2);
    assert_eq!(tx_res.final_effects, 1);

    // 5. Lost NOTIFY on a group of 5 tasks: verify listener PID gone, commit 5 tasks, fresh worker-C claims without hints
    let lost_res = test_lost_notify_group(&db_url, &admin_pool).await?;
    println!(
        "[5. Lost NOTIFY group] listener_pid={}, found_without_hint={}, attempts_each={}, \
         total_effects_for_group={}, completed_by={}",
        lost_res.listener_pid,
        lost_res.found_keys.len(),
        lost_res.max_attempts,
        lost_res.effects_count,
        lost_res.completed_by
    );
    assert_eq!(lost_res.found_keys, lost_res.expected_keys);
    assert_eq!(lost_res.max_attempts, 1);
    assert_eq!(lost_res.effects_count, 5);
    assert_eq!(lost_res.completed_by, "worker-C");

    println!("ADR-W3 EXPERIMENT PASSED!");
    Ok(())
}

async fn setup_schema(pool: &PgPool) -> Result<()> {
    sqlx::query("DROP TABLE IF EXISTS exp_outbox_effects;")
        .execute(pool)
        .await?;
    sqlx::query("DROP TABLE IF EXISTS exp_outbox_ops;")
        .execute(pool)
        .await?;
    sqlx::query(
        r#"
        CREATE TABLE exp_outbox_ops (
            id BIGSERIAL PRIMARY KEY,
            idempotency_key TEXT NOT NULL UNIQUE,
            payload TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            attempts INTEGER NOT NULL DEFAULT 0,
            lease_generation BIGINT NOT NULL DEFAULT 0,
            leased_by TEXT,
            lease_expires_at TIMESTAMPTZ,
            result_note TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
        );
        "#,
    )
    .execute(pool)
    .await?;
    sqlx::query(
        "CREATE INDEX idx_exp_outbox_pending ON exp_outbox_ops (status, lease_expires_at, id);",
    )
    .execute(pool)
    .await?;
    sqlx::query(
        r#"
        CREATE TABLE exp_outbox_effects (
            id BIGSERIAL PRIMARY KEY,
            idempotency_key TEXT NOT NULL,
            executed_by TEXT NOT NULL,
            lease_generation BIGINT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        );
        "#,
    )
    .execute(pool)
    .await?;
    Ok(())
}

/// Common path: claim next available pending or expired-lease task without any ID/key hint.
async fn claim_next_task(
    pool: &PgPool,
    worker_name: &str,
    lease_ttl: Duration,
) -> Result<Option<ClaimedTask>> {
    let ttl_secs = lease_ttl.as_secs_f64();
    let mut tx = pool.begin().await?;
    let maybe_row = sqlx::query(
        r#"
        WITH candidate AS (
            SELECT id
            FROM exp_outbox_ops
            WHERE status = 'pending'
               OR (status = 'leased' AND lease_expires_at <= now())
            ORDER BY id
            LIMIT 1
            FOR UPDATE SKIP LOCKED
        )
        UPDATE exp_outbox_ops o
        SET status = 'leased',
            attempts = o.attempts + 1,
            lease_generation = o.lease_generation + 1,
            leased_by = $1,
            lease_expires_at = now() + make_interval(secs => $2),
            updated_at = now()
        FROM candidate c
        WHERE o.id = c.id
        RETURNING o.id, o.idempotency_key, o.attempts, o.lease_generation
        "#,
    )
    .bind(worker_name)
    .bind(ttl_secs)
    .fetch_optional(&mut *tx)
    .await?;

    tx.commit().await?;

    Ok(maybe_row.map(|r| ClaimedTask {
        id: r.get("id"),
        idempotency_key: r.get("idempotency_key"),
        attempts: r.get("attempts"),
        lease_generation: r.get("lease_generation"),
    }))
}

/// Atomically complete the task and record its synthetic effect ONLY if (id, leased_by, lease_generation) still matches.
async fn complete_task_with_effect(
    pool: &PgPool,
    task: &ClaimedTask,
    worker_name: &str,
    note: &str,
) -> Result<u64> {
    let mut tx = pool.begin().await?;
    let res = sqlx::query(
        r#"
        UPDATE exp_outbox_ops
        SET status = 'done',
            lease_expires_at = NULL,
            result_note = $4,
            updated_at = now()
        WHERE id = $1
          AND status = 'leased'
          AND leased_by = $2
          AND lease_generation = $3
        "#,
    )
    .bind(task.id)
    .bind(worker_name)
    .bind(task.lease_generation)
    .bind(note)
    .execute(&mut *tx)
    .await?;

    let affected = res.rows_affected();
    if affected == 0 {
        tx.rollback().await?;
        return Ok(0);
    }

    sqlx::query(
        "INSERT INTO exp_outbox_effects (idempotency_key, executed_by, lease_generation) VALUES ($1, $2, $3);",
    )
    .bind(&task.idempotency_key)
    .bind(worker_name)
    .bind(task.lease_generation)
    .execute(&mut *tx)
    .await?;

    tx.commit().await?;
    Ok(affected)
}

async fn test_enqueue_idempotency_and_rollback(pool: &PgPool) -> Result<(i64, i64, bool)> {
    let mut expected_keys = BTreeSet::new();
    for i in 1..=100 {
        let key = format!("op-{i:03}");
        expected_keys.insert(key.clone());
        sqlx::query(
            "INSERT INTO exp_outbox_ops (idempotency_key, payload) VALUES ($1, $2) ON CONFLICT (idempotency_key) DO NOTHING",
        )
        .bind(&key)
        .bind(format!("payload-{i:03}"))
        .execute(pool)
        .await?;
    }

    let mut dup_inserted = 0i64;
    for i in 1..=20 {
        let key = format!("op-{i:03}");
        let res = sqlx::query(
            "INSERT INTO exp_outbox_ops (idempotency_key, payload) VALUES ($1, $2) ON CONFLICT (idempotency_key) DO NOTHING",
        )
        .bind(&key)
        .bind("duplicate-attempt")
        .execute(pool)
        .await?;
        dup_inserted += res.rows_affected() as i64;
    }

    let mut rb_tx = pool.begin().await?;
    sqlx::query("INSERT INTO exp_outbox_ops (idempotency_key, payload) VALUES ($1, $2)")
        .bind("op-rollback-001")
        .bind("should-not-exist")
        .execute(&mut *rb_tx)
        .await?;
    rb_tx.rollback().await?;

    let rows: Vec<String> =
        sqlx::query_scalar("SELECT idempotency_key FROM exp_outbox_ops ORDER BY id;")
            .fetch_all(pool)
            .await?;
    let actual_keys: BTreeSet<String> = rows.iter().cloned().collect();
    assert_eq!(actual_keys, expected_keys);

    let rollback_visible: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM exp_outbox_ops WHERE idempotency_key = 'op-rollback-001');",
    )
    .fetch_one(pool)
    .await?;

    Ok((rows.len() as i64, dup_inserted, rollback_visible))
}

async fn test_concurrent_skip_locked(
    pool_a: &PgPool,
    pool_b: &PgPool,
    admin_pool: &PgPool,
) -> Result<(String, String, HashMap<String, i64>, i64)> {
    // Controlled overlap: A holds row lock in transaction while B skips it and gets another row
    let mut tx_a = pool_a.begin().await?;
    let row_a = sqlx::query(
        "SELECT id, idempotency_key FROM exp_outbox_ops WHERE status = 'pending' ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED",
    )
    .fetch_one(&mut *tx_a)
    .await?;
    let id_a: i64 = row_a.get("id");
    let key_a: String = row_a.get("idempotency_key");

    let mut tx_b = pool_b.begin().await?;
    let row_b = sqlx::query(
        "SELECT id, idempotency_key FROM exp_outbox_ops WHERE status = 'pending' ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED",
    )
    .fetch_one(&mut *tx_b)
    .await?;
    let id_b: i64 = row_b.get("id");
    let key_b: String = row_b.get("idempotency_key");

    sqlx::query(
        "UPDATE exp_outbox_ops SET status = 'done', attempts = 1, lease_generation = 1, leased_by = 'worker-A', result_note = 'overlap-ok', updated_at = now() WHERE id = $1",
    )
    .bind(id_a)
    .execute(&mut *tx_a)
    .await?;
    sqlx::query("INSERT INTO exp_outbox_effects (idempotency_key, executed_by, lease_generation) VALUES ($1, 'worker-A', 1);")
        .bind(&key_a)
        .execute(&mut *tx_a)
        .await?;
    tx_a.commit().await?;

    sqlx::query(
        "UPDATE exp_outbox_ops SET status = 'done', attempts = 1, lease_generation = 1, leased_by = 'worker-B', result_note = 'overlap-ok', updated_at = now() WHERE id = $1",
    )
    .bind(id_b)
    .execute(&mut *tx_b)
    .await?;
    sqlx::query("INSERT INTO exp_outbox_effects (idempotency_key, executed_by, lease_generation) VALUES ($1, 'worker-B', 1);")
        .bind(&key_b)
        .execute(&mut *tx_b)
        .await?;
    tx_b.commit().await?;

    // Drain remaining 98 operations concurrently using claim_next_task + complete_task_with_effect
    let (res_a, res_b) = tokio::join!(
        drain_worker(pool_a, "worker-A"),
        drain_worker(pool_b, "worker-B"),
    );
    res_a?;
    res_b?;

    let rows = sqlx::query(
        "SELECT idempotency_key, status, attempts, leased_by FROM exp_outbox_ops ORDER BY id;",
    )
    .fetch_all(admin_pool)
    .await?;

    let mut counts = HashMap::new();
    let mut done_count = 0i64;
    for r in rows {
        let status: String = r.get("status");
        let attempts: i32 = r.get("attempts");
        let owner: String = r.get("leased_by");
        assert_eq!(status, "done");
        assert_eq!(attempts, 1);
        done_count += 1;
        *counts.entry(owner).or_insert(0) += 1;
    }

    let total_effects: i64 = sqlx::query_scalar("SELECT COUNT(*) FROM exp_outbox_effects;")
        .fetch_one(admin_pool)
        .await?;
    assert_eq!(total_effects, 100);

    Ok((key_a, key_b, counts, done_count))
}

async fn drain_worker(pool: &PgPool, worker_name: &str) -> Result<Vec<String>> {
    let mut completed_keys = Vec::new();
    let deadline = Instant::now() + SCENARIO_DEADLINE;
    while Instant::now() < deadline {
        let Some(task) = claim_next_task(pool, worker_name, Duration::from_secs(10)).await? else {
            return Ok(completed_keys);
        };
        let key = task.idempotency_key.clone();
        let affected = complete_task_with_effect(pool, &task, worker_name, "concurrent-ok").await?;
        anyhow::ensure!(
            affected == 1,
            "expected 1 affected row for {key}, got {affected}"
        );
        completed_keys.push(key);
        tokio::task::yield_now().await;
    }
    anyhow::bail!("drain_worker {worker_name} exceeded deadline")
}

async fn test_failure_before_commit(
    db_url: &str,
    pool_b: &PgPool,
    admin_pool: &PgPool,
) -> Result<(String, i32, String, i64)> {
    sqlx::query("INSERT INTO exp_outbox_ops (idempotency_key, payload) VALUES ($1, $2);")
        .bind("op-fail-before-commit")
        .bind("crash-before-commit")
        .execute(admin_pool)
        .await?;

    let opts: PgConnectOptions = db_url.parse()?;
    let mut conn_a = PgConnection::connect_with(&opts).await?;
    sqlx::query("BEGIN;").execute(&mut conn_a).await?;
    sqlx::query(
        "SELECT id FROM exp_outbox_ops WHERE status = 'pending' ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED;",
    )
    .fetch_one(&mut conn_a)
    .await?;
    // Drop connection before COMMIT
    conn_a.close().await?;

    // Worker B uses the common claim_next_task path (no ID/key hint)
    let task_b = claim_next_task(pool_b, "worker-B", Duration::from_secs(10))
        .await?
        .context("worker-B expected to claim op-fail-before-commit")?;
    assert_eq!(task_b.idempotency_key, "op-fail-before-commit");
    let affected =
        complete_task_with_effect(pool_b, &task_b, "worker-B", "recovered-before-commit").await?;
    assert_eq!(affected, 1);

    let row = sqlx::query("SELECT leased_by, attempts, status FROM exp_outbox_ops WHERE id = $1;")
        .bind(task_b.id)
        .fetch_one(admin_pool)
        .await?;
    let effects: i64 = sqlx::query_scalar(
        "SELECT COUNT(*) FROM exp_outbox_effects WHERE idempotency_key = 'op-fail-before-commit';",
    )
    .fetch_one(admin_pool)
    .await?;

    Ok((
        row.get("leased_by"),
        row.get("attempts"),
        row.get("status"),
        effects,
    ))
}

struct StaleOwnerResult {
    gen_a: i64,
    gen_b: i64,
    stale_rows_while_b_active: u64,
    stale_rows_after_b_done: u64,
    final_owner: String,
    attempts: i32,
    effects_count: i64,
    elapsed_ms: u128,
}

async fn test_stale_owner_and_lease_reclaim(
    pool_a: &PgPool,
    pool_b: &PgPool,
    admin_pool: &PgPool,
) -> Result<StaleOwnerResult> {
    sqlx::query("INSERT INTO exp_outbox_ops (idempotency_key, payload) VALUES ($1, $2);")
        .bind("op-stale-owner-001")
        .bind("stale-owner-payload")
        .execute(admin_pool)
        .await?;

    // 1. Worker A claims with 1s lease and saves its generation
    let task_a = claim_next_task(pool_a, "worker-A", Duration::from_secs(1))
        .await?
        .context("worker-A failed to claim op-stale-owner-001")?;
    assert_eq!(task_a.idempotency_key, "op-stale-owner-001");
    assert_eq!(task_a.attempts, 1);

    // 2. Worker B polls claim_next_task until lease expires and B takes ownership
    let t0 = Instant::now();
    let deadline = t0 + SCENARIO_DEADLINE;
    let task_b = loop {
        if let Some(t) = claim_next_task(pool_b, "worker-B", Duration::from_secs(10)).await? {
            break t;
        }
        anyhow::ensure!(
            Instant::now() < deadline,
            "worker-B did not reclaim op-stale-owner-001 within deadline"
        );
        tokio::time::sleep(Duration::from_millis(50)).await;
    };
    let elapsed_ms = t0.elapsed().as_millis();
    assert_eq!(task_b.idempotency_key, "op-stale-owner-001");
    assert_eq!(task_b.attempts, 2);
    assert!(task_b.lease_generation > task_a.lease_generation);

    // 3. While B holds the active lease, A attempts stale completion -> 0 rows, 0 effects
    let stale_while_active =
        complete_task_with_effect(pool_a, &task_a, "worker-A", "stale-write-1").await?;
    let effects_mid: i64 = sqlx::query_scalar(
        "SELECT COUNT(*) FROM exp_outbox_effects WHERE idempotency_key = 'op-stale-owner-001';",
    )
    .fetch_one(admin_pool)
    .await?;
    assert_eq!(effects_mid, 0);

    // 4. B completes the task
    let b_affected =
        complete_task_with_effect(pool_b, &task_b, "worker-B", "completed-by-b").await?;
    assert_eq!(b_affected, 1);

    // 5. After B completed, A repeats stale completion -> 0 rows, B's result preserved
    let stale_after_done =
        complete_task_with_effect(pool_a, &task_a, "worker-A", "stale-write-2").await?;

    let row = sqlx::query(
        "SELECT leased_by, attempts, status, result_note FROM exp_outbox_ops WHERE id = $1;",
    )
    .bind(task_b.id)
    .fetch_one(admin_pool)
    .await?;
    let status: String = row.get("status");
    let note: String = row.get("result_note");
    assert_eq!(status, "done");
    assert_eq!(note, "completed-by-b");

    let effects_count: i64 = sqlx::query_scalar(
        "SELECT COUNT(*) FROM exp_outbox_effects WHERE idempotency_key = 'op-stale-owner-001';",
    )
    .fetch_one(admin_pool)
    .await?;

    Ok(StaleOwnerResult {
        gen_a: task_a.lease_generation,
        gen_b: task_b.lease_generation,
        stale_rows_while_b_active: stale_while_active,
        stale_rows_after_b_done: stale_after_done,
        final_owner: row.get("leased_by"),
        attempts: row.get("attempts"),
        effects_count,
        elapsed_ms,
    })
}

struct TxBoundaryResult {
    effects_after_rollback: i64,
    status_after_rollback: String,
    final_status: String,
    final_attempts: i32,
    final_effects: i64,
    elapsed_ms: u128,
}

async fn test_transactional_boundary(
    pool_a: &PgPool,
    pool_b: &PgPool,
    admin_pool: &PgPool,
) -> Result<TxBoundaryResult> {
    sqlx::query("INSERT INTO exp_outbox_ops (idempotency_key, payload) VALUES ($1, $2);")
        .bind("op-tx-boundary-001")
        .bind("tx-boundary-payload")
        .execute(admin_pool)
        .await?;

    // Worker A claims with 1s lease, writes effect inside tx, then aborts before updating ops to done
    let task_a = claim_next_task(pool_a, "worker-A", Duration::from_secs(1))
        .await?
        .context("worker-A failed to claim op-tx-boundary-001")?;
    {
        let mut tx = pool_a.begin().await?;
        sqlx::query(
            "INSERT INTO exp_outbox_effects (idempotency_key, executed_by, lease_generation) VALUES ($1, 'worker-A', $2);",
        )
        .bind(&task_a.idempotency_key)
        .bind(task_a.lease_generation)
        .execute(&mut *tx)
        .await?;
        // Interrupted before updating exp_outbox_ops -> rollback
        tx.rollback().await?;
    }

    let effects_after_rollback: i64 = sqlx::query_scalar(
        "SELECT COUNT(*) FROM exp_outbox_effects WHERE idempotency_key = 'op-tx-boundary-001';",
    )
    .fetch_one(admin_pool)
    .await?;
    let status_after_rollback: String =
        sqlx::query_scalar("SELECT status FROM exp_outbox_ops WHERE id = $1;")
            .bind(task_a.id)
            .fetch_one(admin_pool)
            .await?;

    // Worker B recovers via claim_next_task after lease expiry
    let t0 = Instant::now();
    let deadline = t0 + SCENARIO_DEADLINE;
    let task_b = loop {
        if let Some(t) = claim_next_task(pool_b, "worker-B", Duration::from_secs(10)).await? {
            break t;
        }
        anyhow::ensure!(
            Instant::now() < deadline,
            "worker-B did not reclaim op-tx-boundary-001 within deadline"
        );
        tokio::time::sleep(Duration::from_millis(50)).await;
    };
    let elapsed_ms = t0.elapsed().as_millis();

    let affected = complete_task_with_effect(pool_b, &task_b, "worker-B", "tx-recovered").await?;
    assert_eq!(affected, 1);

    let row = sqlx::query("SELECT status, attempts FROM exp_outbox_ops WHERE id = $1;")
        .bind(task_b.id)
        .fetch_one(admin_pool)
        .await?;
    let final_effects: i64 = sqlx::query_scalar(
        "SELECT COUNT(*) FROM exp_outbox_effects WHERE idempotency_key = 'op-tx-boundary-001';",
    )
    .fetch_one(admin_pool)
    .await?;

    Ok(TxBoundaryResult {
        effects_after_rollback,
        status_after_rollback,
        final_status: row.get("status"),
        final_attempts: row.get("attempts"),
        final_effects,
        elapsed_ms,
    })
}

struct LostNotifyGroupResult {
    listener_pid: i32,
    expected_keys: BTreeSet<String>,
    found_keys: BTreeSet<String>,
    max_attempts: i32,
    effects_count: i64,
    completed_by: String,
}

async fn test_lost_notify_group(
    db_url: &str,
    admin_pool: &PgPool,
) -> Result<LostNotifyGroupResult> {
    // 1. Connect dedicated PgListener with unique application_name, verify ping, record its exact PID
    let mut opts: PgConnectOptions = db_url.parse()?;
    opts = opts.application_name("adr_w3_dedicated_listener");
    let listener_pool = PgPoolOptions::new()
        .max_connections(1)
        .connect_with(opts)
        .await?;
    let mut listener = PgListener::connect_with(&listener_pool).await?;
    listener.listen("exp_outbox_events").await?;

    let listener_pid: i32 = sqlx::query_scalar(
        "SELECT pid FROM pg_stat_activity WHERE application_name = 'adr_w3_dedicated_listener' AND pid <> pg_backend_pid();",
    )
    .fetch_one(admin_pool)
    .await
    .context("failed to query listener PID")?;

    sqlx::query("SELECT pg_notify('exp_outbox_events', 'ping');")
        .execute(admin_pool)
        .await?;
    let ping = tokio::time::timeout(Duration::from_secs(3), listener.recv()).await??;
    assert_eq!(ping.payload(), "ping");

    // 2. Close listener and its pool, and wait until this exact PID disappears from pg_stat_activity
    drop(listener);
    listener_pool.close().await;
    let pid_deadline = Instant::now() + SCENARIO_DEADLINE;
    loop {
        let still_alive: bool =
            sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM pg_stat_activity WHERE pid = $1);")
                .bind(listener_pid)
                .fetch_one(admin_pool)
                .await?;
        if !still_alive {
            break;
        }
        anyhow::ensure!(
            Instant::now() < pid_deadline,
            "listener PID {listener_pid} did not disappear within deadline"
        );
        tokio::time::sleep(Duration::from_millis(50)).await;
    }

    // 3. While no listener exists, commit 5 tasks + NOTIFY
    let mut expected_keys = BTreeSet::new();
    let mut tx = admin_pool.begin().await?;
    for i in 1..=5 {
        let key = format!("op-lost-group-{i:03}");
        expected_keys.insert(key.clone());
        sqlx::query("INSERT INTO exp_outbox_ops (idempotency_key, payload) VALUES ($1, $2);")
            .bind(&key)
            .bind(format!("lost-notify-payload-{i:03}"))
            .execute(&mut *tx)
            .await?;
        sqlx::query("SELECT pg_notify('exp_outbox_events', $1);")
            .bind(&key)
            .execute(&mut *tx)
            .await?;
    }
    tx.commit().await?;

    // 4. Start fresh worker-C with NO hint of IDs/keys and NO new NOTIFY -> drain via claim_next_task
    let pool_c = PgPoolOptions::new()
        .max_connections(1)
        .connect(db_url)
        .await?;
    let found_vec = drain_worker(&pool_c, "worker-C").await?;
    let found_keys: BTreeSet<String> = found_vec.into_iter().collect();

    let max_attempts: i32 = sqlx::query_scalar(
        "SELECT COALESCE(MAX(attempts), 0) FROM exp_outbox_ops WHERE idempotency_key LIKE 'op-lost-group-%';",
    )
    .fetch_one(admin_pool)
    .await?;
    let effects_count: i64 = sqlx::query_scalar(
        "SELECT COUNT(*) FROM exp_outbox_effects WHERE idempotency_key LIKE 'op-lost-group-%';",
    )
    .fetch_one(admin_pool)
    .await?;
    let owners: Vec<String> = sqlx::query_scalar(
        "SELECT DISTINCT leased_by FROM exp_outbox_ops WHERE idempotency_key LIKE 'op-lost-group-%';",
    )
    .fetch_all(admin_pool)
    .await?;
    assert_eq!(owners, vec!["worker-C".to_string()]);

    Ok(LostNotifyGroupResult {
        listener_pid,
        expected_keys,
        found_keys,
        max_attempts,
        effects_count,
        completed_by: "worker-C".to_string(),
    })
}
