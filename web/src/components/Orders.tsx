import { useCallback, useEffect, useState, type FormEvent } from "react";
import { RefreshCw } from "lucide-react";
import { call, newId, type Order, type OrderPage, type PublishedEvent, type Result } from "../api";
import { Button, Field, Outcome, StatusPill } from "./ui";

export interface PayDraft {
  order_id: string;
  amount: string;
  currency: string;
}

const money = (o: Order) => `${Number(o.total).toFixed(2)} ${o.currency}`;
const when = new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });

function CreateOrder({ onCreated }: { onCreated: () => void }) {
  const [orderId, setOrderId] = useState(() => newId("ord"));
  const [email, setEmail] = useState("");
  const [total, setTotal] = useState("49.90");
  const [currency, setCurrency] = useState("USD");
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<Result<PublishedEvent> | null>(null);

  async function submit(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    const res = await call<PublishedEvent>("POST", "/orders", { order_id: orderId, customer_email: email, total, currency });
    setBusy(false);
    setResult(res);
    if (res.ok) {
      setOrderId(newId("ord"));
      onCreated();
    }
  }

  return (
    <section className="block" aria-labelledby="new-order">
      <h2 id="new-order">New order</h2>
      <form className="form-grid" onSubmit={submit}>
        <Field label="Order ID" value={orderId} onChange={(e) => setOrderId(e.target.value)} required pattern="[A-Za-z0-9_\-]+" maxLength={64} />
        <Field label="Customer email" type="email" value={email} onChange={(e) => setEmail(e.target.value)} required placeholder="buyer@example.com" />
        <Field label="Total" inputMode="decimal" value={total} onChange={(e) => setTotal(e.target.value)} required />
        <Field label="Currency" value={currency} onChange={(e) => setCurrency(e.target.value.toUpperCase())} required minLength={3} maxLength={3} />
        <div className="form-actions">
          <Button variant="primary" type="submit" busy={busy}>
            Create order
          </Button>
        </div>
      </form>
      <Outcome result={result} success={<>order.created published, event <code>{result?.data?.event_id.slice(0, 8)}</code></>} />
    </section>
  );
}

function OrderRow({ order, onChanged, onPay }: { order: Order; onChanged: (o: Order) => void; onPay: (d: PayDraft) => void }) {
  const [cancelling, setCancelling] = useState(false);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<Result<unknown> | null>(null);

  async function refresh() {
    const res = await call<Order>("GET", `/orders/${encodeURIComponent(order.order_id)}`);
    if (res.ok && res.data) onChanged(res.data);
    else setResult(res);
  }

  async function cancel(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    const res = await call<PublishedEvent>("POST", `/orders/${encodeURIComponent(order.order_id)}/cancel`, reason ? { reason } : undefined);
    setBusy(false);
    setResult(res);
    if (res.ok) {
      setCancelling(false);
      await refresh();
    }
  }

  return (
    <>
      <tr>
        <td className="c-id">
          <button className="link mono" onClick={refresh} title="Fetch this order again">
            {order.order_id}
          </button>
        </td>
        <td className="c-cust truncate">{order.customer_email}</td>
        <td className="c-total num">{money(order)}</td>
        <td className="c-status">
          <StatusPill key={order.status} status={order.status} />
        </td>
        <td className="c-upd muted nowrap">{when.format(new Date(order.updated_at))}</td>
        <td className="c-act row-actions">
          {order.status === "created" && (
            <>
              <Button onClick={() => onPay({ order_id: order.order_id, amount: Number(order.total).toFixed(2), currency: order.currency })}>Pay</Button>
              <Button onClick={() => setCancelling(!cancelling)} aria-expanded={cancelling}>
                Cancel
              </Button>
            </>
          )}
        </td>
      </tr>
      {(cancelling || (result && !result.ok) || order.cancel_reason) && (
        <tr className="sub-row">
          <td colSpan={6}>
            {cancelling ? (
              <form className="inline-form" onSubmit={cancel}>
                <input className="input" placeholder="Reason (optional)" value={reason} onChange={(e) => setReason(e.target.value)} maxLength={500} autoFocus />
                <Button variant="danger" type="submit" busy={busy}>
                  Cancel order
                </Button>
                <Button type="button" onClick={() => setCancelling(false)}>
                  Keep it
                </Button>
              </form>
            ) : result && !result.ok ? (
              <Outcome result={result} success={null} />
            ) : (
              <p className="muted">Cancelled: {order.cancel_reason}</p>
            )}
          </td>
        </tr>
      )}
    </>
  );
}

function OrderList({ reloadKey, onPay }: { reloadKey: number; onPay: (d: PayDraft) => void }) {
  const [orders, setOrders] = useState<Order[]>([]);
  const [nextToken, setNextToken] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<Result<unknown> | null>(null);
  const [findId, setFindId] = useState("");

  const load = useCallback(async (token?: string) => {
    setLoading(true);
    const qs = new URLSearchParams({ limit: "20" });
    if (token) qs.set("next_token", token);
    const res = await call<OrderPage>("GET", `/orders?${qs}`);
    setLoading(false);
    if (!res.ok || !res.data) return setError(res);
    setError(null);
    const page = res.data;
    setOrders((prev) => (token ? [...prev, ...page.items] : page.items));
    setNextToken(page.next_token);
  }, []);

  useEffect(() => {
    load();
  }, [load, reloadKey]);

  async function find(e: FormEvent) {
    e.preventDefault();
    const id = findId.trim();
    if (!id) return;
    const res = await call<Order>("GET", `/orders/${encodeURIComponent(id)}`);
    if (!res.ok || !res.data) return setError(res);
    setError(null);
    const found = res.data;
    setOrders((prev) => [found, ...prev.filter((o) => o.order_id !== found.order_id)]);
  }

  const replace = (o: Order) => setOrders((prev) => prev.map((p) => (p.order_id === o.order_id ? o : p)));

  return (
    <section className="block" aria-labelledby="orders">
      <div className="block-head">
        <h2 id="orders">Orders</h2>
        <form className="inline-form" onSubmit={find} role="search">
          <input className="input input-sm" placeholder="Find by order ID" value={findId} onChange={(e) => setFindId(e.target.value)} aria-label="Order ID" />
          <Button type="submit">Find</Button>
        </form>
        <Button onClick={() => load()} busy={loading} aria-label="Reload orders" title="Reload">
          <RefreshCw size={15} strokeWidth={2} className={loading ? "spin" : undefined} />
        </Button>
      </div>
      {error && <Outcome result={error} success={null} />}
      {orders.length === 0 && !loading && !error ? (
        <p className="empty">No orders yet. Create one above and it will appear here.</p>
      ) : (
        <div className="table-wrap">
          <table className="orders-table">
            <thead>
              <tr>
                <th>Order</th>
                <th>Customer</th>
                <th className="num">Total</th>
                <th>Status</th>
                <th>Updated</th>
                <th>
                  <span className="sr-only">Actions</span>
                </th>
              </tr>
            </thead>
            <tbody>
              {orders.map((o) => (
                <OrderRow key={o.order_id} order={o} onChanged={replace} onPay={onPay} />
              ))}
            </tbody>
          </table>
        </div>
      )}
      {nextToken && (
        <Button onClick={() => load(nextToken)} busy={loading}>
          Load more
        </Button>
      )}
    </section>
  );
}

export function Orders({ onPay }: { onPay: (d: PayDraft) => void }) {
  const [reloadKey, setReloadKey] = useState(0);
  return (
    <>
      <CreateOrder onCreated={() => setReloadKey((k) => k + 1)} />
      <OrderList reloadKey={reloadKey} onPay={onPay} />
    </>
  );
}
