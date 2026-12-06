import { mkdirSync } from "node:fs";
import path from "node:path";
import { DatabaseSync } from "node:sqlite";

let dbInstance: DatabaseSync | null = null;

function resolveDbPath(): string {
  const configured = process.env.WAITLIST_DB_PATH?.trim();
  if (configured) {
    return path.resolve(configured);
  }
  return path.join(process.cwd(), "data", "waitlist.sqlite");
}

/**
 * Returns a singleton SQLite connection backed by a persistent file on disk.
 */
export function getDb(): DatabaseSync {
  if (dbInstance) {
    return dbInstance;
  }

  const dbPath = resolveDbPath();
  mkdirSync(path.dirname(dbPath), { recursive: true });

  const db = new DatabaseSync(dbPath);
  db.exec(`
    PRAGMA journal_mode = WAL;
    PRAGMA busy_timeout = 5000;
    CREATE TABLE IF NOT EXISTS applications (
      email TEXT PRIMARY KEY NOT NULL,
      providers TEXT NOT NULL,
      created INTEGER NOT NULL,
      confirmed INTEGER,
      token TEXT,
      visitor TEXT
    );
    CREATE TABLE IF NOT EXISTS visits (
      id TEXT PRIMARY KEY NOT NULL,
      created INTEGER NOT NULL
    );
  `);

  dbInstance = db;
  return db;
}
