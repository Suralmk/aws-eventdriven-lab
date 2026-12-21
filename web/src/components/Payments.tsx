import { useEffect, useRef, useState, type FormEvent } from "react";
import { call, newId, type Order, type PublishedEvent, type Result } from "../api";
import type { PayDraft } from "./Orders";
import { Button, Field, Outcome, StatusPill } from "./ui";

export function Payments({ draft }: { draft: PayDraft | null }) {
  const [paymentId, setPaymentId] = useState(() => newId("pay"));
  const [orderId, setOrderId] = useState(draft?.order_id ?? "");
  const [amount, setAmount] = useState(draft?.amount ?? "");
  const [currency, setCurrency] = useState(draft?.currency ?? "USD");
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<Result<PublishedEvent> | null>(null);
  const [order, setOrder] = useState<Order | null>(null);
  const [watching, setWatching] = useState(false);
  const run = useRef(0);

  useEffect(() => () => void run.current++, []);

  useEffect(() => {
    if (!draft) return;
    setOrderId(draft.order_id);
    setAmount(draft.amount);
    setCurrency(draft.currency);
  }, [draft]);

  async function submit(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    setOrder(null);
    const res = await call<PublishedEvent>("POST", "/payments", { payment_id: paymentId, order_id: orderId, amount, currency });
    setBusy(false);
    setResult(res);
    if (res.ok) {
      setPaymentId(newId("pay"));
      watch(orderId);
    }
  }

  /** The worker applies the payment asynchronously: look up to 5 times, 2 s apart. */
  async function watch(id: string) {
    const mine = ++run.current;
    setWatching(true);
    for (let i = 0; i < 5 && run.current === mine; i++) {
      await new Promise((r) => setTimeout(r, i === 0 ? 1000 : 2000));
      if (run.current !== mine) break;
      const res = await call<Order>("GET", `/orders/${encodeURIComponent(id)}`);
      if (!res.ok || !res.data) break;
      setOrder(res.data);
      if (res.data.status === "paid") break;
    }
    if (run.current === mine) setWatching(false);
  }

  return (
    <section className="block" aria-labelledby="new-payment">
      <h2 id="new-payment">Capture payment</h2>
      <p className="lede">
        Goes to the <code>payments.fifo</code> queue. The payments worker marks the order <StatusPill status="paid" /> a few seconds after the 202.
      </p>
      <form className="form-grid" onSubmit={submit}>
        <Field label="Payment ID" value={paymentId} onChange={(e) => setPaymentId(e.target.value)} required pattern="[A-Za-z0-9_\-]+" maxLength={64} hint="Same ID twice is deduplicated by the FIFO queue." />
        <Field label="Order ID" value={orderId} onChange={(e) => setOrderId(e.target.value)} required pattern="[A-Za-z0-9_\-]+" maxLength={64} placeholder="ord-…" />
        <Field label="Amount" inputMode="decimal" value={amount} onChange={(e) => setAmount(e.target.value)} required placeholder="49.90" />
        <Field label="Currency" value={currency} onChange={(e) => setCurrency(e.target.value.toUpperCase())} required minLength={3} maxLength={3} />
        <div className="form-actions">
          <Button variant="primary" type="submit" busy={busy}>
            Capture payment
          </Button>
          {result?.ok && !watching && (
            <Button type="button" onClick={() => watch(orderId)}>
              Check order status
            </Button>
          )}
        </div>
      </form>
      <Outcome result={result} success={<>payment.captured queued, event <code>{result?.data?.event_id.slice(0, 8)}</code></>} />
      {order && (
        <p className="outcome">
          <code>{order.order_id}</code> is <StatusPill key={order.status} status={order.status} />
          {order.status !== "paid" && <span className="muted">{watching ? "Waiting for the payments worker…" : "Not paid yet. The worker may be slow, or the payment went to payments-dlq.fifo."}</span>}
        </p>
      )}
    </section>
  );
}
