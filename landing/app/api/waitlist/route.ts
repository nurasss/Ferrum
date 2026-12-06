import { getDb } from "@/db";

const ALLOWED_PROVIDERS = [
  "Gmail",
  "Яндекс Почта",
  "Mail.ru",
  "Outlook",
  "iCloud",
  "Другой",
];

export async function POST(req: Request) {
  let data: { email?: unknown; providers?: unknown; visitor?: unknown };
  try {
    data = (await req.json()) as {
      email?: unknown;
      providers?: unknown;
      visitor?: unknown;
    };
  } catch {
    return new Response(null, { status: 400 });
  }

  const email = String(data?.email || "").trim().toLowerCase();
  if (
    email.length > 254 ||
    !/^\S+@[^\s@]+\.[^\s@]+$/.test(email) ||
    !Array.isArray(data?.providers) ||
    !data.providers.every((v: unknown) => ALLOWED_PROVIDERS.includes(String(v)))
  ) {
    return new Response(null, { status: 400 });
  }

  const token = crypto.randomUUID();
  const visitor =
    typeof data.visitor === "string" ? data.visitor.slice(0, 36) : null;
  const providers = JSON.stringify(
    [...new Set(data.providers.map((v) => String(v)))].sort()
  );

  const inserted = getDb()
    .prepare(
      "INSERT INTO applications (email, providers, created, token, visitor) VALUES (?, ?, ?, ?, ?) ON CONFLICT(email) DO NOTHING RETURNING email"
    )
    .get(email, providers, Date.now(), token, visitor) as
    | { email: string }
    | undefined;

  const resendApiKey = process.env.RESEND_API_KEY;
  const mailFrom = process.env.MAIL_FROM;
  if (inserted && resendApiKey && mailFrom) {
    const url = new URL("/api/confirm", req.url);
    url.searchParams.set("token", token);
    const result = await fetch("https://api.resend.com/emails", {
      method: "POST",
      headers: {
        Authorization: "Bearer " + resendApiKey,
        "Content-Type": "application/json",
      },
      body: JSON.stringify({
        from: mailFrom,
        to: email,
        subject: "Подтвердите адрес для Ferrum",
        text:
          "Подтвердите заявку на тестирование Ferrum по ссылке: " + url,
      }),
    });
    if (!result.ok) {
      console.error("Email delivery failed", result.status);
    }
  }

  return Response.json({ ok: true });
}
