import { getDb } from "@/db";

export async function GET(req: Request) {
  const token = new URL(req.url).searchParams.get("token") || "";
  const row = token
    ? (getDb()
        .prepare(
          "UPDATE applications SET confirmed = ?, token = NULL WHERE token = ? RETURNING confirmed"
        )
        .get(Date.now(), token) as { confirmed: number } | undefined)
    : undefined;

  return new Response(
    row
      ? "Адрес подтверждён. Спасибо за интерес к Ferrum!"
      : "Ссылка уже использована или недействительна.",
    {
      headers: {
        "Content-Type": "text/plain; charset=utf-8",
        "Cache-Control": "no-store",
      },
    }
  );
}
