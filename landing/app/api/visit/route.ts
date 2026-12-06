import { getDb } from "@/db";

export async function POST(request: Request) {
  let body: { id?: unknown };
  try {
    body = (await request.json()) as { id?: unknown };
  } catch {
    return new Response(null, { status: 400 });
  }

  const id = body?.id;
  if (typeof id !== "string" || !/^[-0-9a-f]{36}$/.test(id)) {
    return new Response(null, { status: 400 });
  }

  getDb()
    .prepare("INSERT INTO visits (id, created) VALUES (?, ?) ON CONFLICT(id) DO NOTHING")
    .run(id, Date.now());

  return new Response(null, { status: 204 });
}
