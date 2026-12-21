import { useState, useEffect, useRef } from "react";
import { createRoot } from "react-dom/client";
import L from "leaflet";
import "leaflet/dist/leaflet.css";
import { Bike, ArrowRight, LogOut, MapPin, Route, Radio } from "lucide-react";
import "./style.css";
const origin = (import.meta.env.VITE_API_URL || "").replace(/\/$/, "");
type Row = Record<string, any>;
const brand = (
  <strong className="brand">
    <Radio />
    Tomato <em>Live</em>
  </strong>
);
function MapView({ points }: { points: Row[] }) {
  const node = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const m = L.map(node.current!).setView([16.3067, 80.4365], 13);
    L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
      attribution: "© OpenStreetMap contributors",
    }).addTo(m);
    const bounds = L.latLngBounds([]);
    points.filter(Boolean).forEach((p) => {
      const at = L.latLng(p.lat, p.lng);
      bounds.extend(at);
      L.circleMarker(at, {
        radius: 8,
        color: "white",
        fillColor: p.color || "#de362b",
        fillOpacity: 1,
      })
        .addTo(m)
        .bindTooltip(p.label || "Rider");
    });
    if (bounds.isValid())
      m.fitBounds(bounds, { maxZoom: 15, padding: [25, 25] });
    return () => {
      m.remove();
    };
  }, [JSON.stringify(points)]);
  return <div ref={node} className="map" />;
}
function App() {
  const [token, setToken] = useState(""),
    [me, user] = useState<Row>({}),
    [register, reg] = useState(false),
    [role, choose] = useState("CUSTOMER"),
    [error, err] = useState(""),
    [busy, loading] = useState(false),
    [orders, list] = useState<Row[]>([]),
    [shops, setShops] = useState<Row[]>([]),
    [fleet, riders] = useState<Row[]>([]),
    [stats, summary] = useState<Row>({}),
    [offers, inbox] = useState<Row[]>([]),
    [id, select] = useState(""),
    [live, set] = useState<Row>({}),
    [answer, say] = useState(""),
    [history, timeline] = useState<Row[]>([]),
    [share, shareGPS] = useState(false),
    [demo, enable] = useState(false),
    [now, tick] = useState(Date.now());
  const customer = me.role === "CUSTOMER",
    rider = me.role === "RIDER",
    admin = me.role === "ADMIN",
    rp = "/riders/" + me.id;
  async function api(path: string, data?: Row, key?: string, auth = token) {
    const res = await fetch(origin + "/api" + path, {
      method: data ? "POST" : "GET",
      headers: {
        Authorization: "Bearer " + auth,
        "Content-Type": "application/json",
        ...(key ? { "Idempotency-Key": key } : {}),
      },
      body: JSON.stringify(data),
    });
    const b = await res.json();
    if (!res.ok) throw Error(b.error?.message || "Service unavailable");
    return b;
  }
  async function refresh() {
    if (!token) return;
    list(await api(rider ? rp + "/assignments" : "/orders"));
    if (rider) {
      summary(await api(rp));
      inbox((await api(rp + "/offers")).offers);
    }
    if (admin) {
      summary(await api("/admin/dashboard"));
      riders(await api("/admin/riders"));
    }
  }
  async function act(fn: () => Promise<any>) {
    loading(true);
    err("");
    try {
      await fn();
      await refresh();
    } catch (e: any) {
      err(e.message);
    } finally {
      loading(false);
    }
  }
  useEffect(() => {
    if (!token) return;
    if (customer) {
      api("/restaurants")
        .then(setShops)
        .catch((e) => err(e.message));
      fetch(origin + "/openapi.json")
        .then((r) => r.json())
        .then((b) => enable(!!b.paths["/api/demo/pay/{id}"]))
        .catch(() => enable(false));
    }
    const load = () => refresh().catch((e) => err(e.message));
    load();
    const t = setInterval(load, 5000),
      clock = setInterval(() => tick(Date.now()), 1000);
    return () => {
      clearInterval(t);
      clearInterval(clock);
    };
  }, [token]);
  useEffect(() => {
    if (!id || !customer) return;
    const ctrl = new AbortController();
    say("");
    set({});
    timeline([]);
    async function connect() {
      while (!ctrl.signal.aborted) {
        try {
          const res = await fetch(origin + "/api/orders/" + id + "/track", {
            headers: { Authorization: "Bearer " + token },
            signal: ctrl.signal,
          });
          if (!res.ok) throw Error("Tracking unavailable");
          const reader = res
            .body!.pipeThrough(new TextDecoderStream())
            .getReader();
          let buf = "",
            version = -1;
          while (true) {
            const { value, done } = await reader.read();
            if (done) break;
            buf += value;
            const frames = buf.split("\n\n");
            buf = frames.pop()!;
            for (const f of frames) {
              const line = f.split("\n").find((x) => x.startsWith("data: "));
              if (!line) continue;
              const o = JSON.parse(line.slice(6));
              set(o);
              if (version !== o.version) {
                version = o.version;
                const h = await api("/orders/" + id + "/history");
                if (!ctrl.signal.aborted) timeline(h);
              }
              if (["DELIVERED", "CANCELLED"].includes(o.status)) return;
            }
          }
        } catch {
          if (ctrl.signal.aborted) return;
        }
        await new Promise((r) => setTimeout(r, 2000));
      }
    }
    connect();
    return () => ctrl.abort();
  }, [id]);
  useEffect(() => {
    if (!share) return;
    const send = () =>
      navigator.geolocation.getCurrentPosition(
        (p) =>
          api(rp + "/location", {
            lat: p.coords.latitude,
            lng: p.coords.longitude,
          }).catch((e) => err(e.message)),
        (e) => {
          err(e.message);
          shareGPS(false);
        },
      );
    send();
    const t = setInterval(send, 5000);
    return () => clearInterval(t);
  }, [share]);
  function coords(d: FormData) {
    return { lat: Number(d.get("lat")), lng: Number(d.get("lng")) };
  }
  const fields = (
    <div className="grid grid-cols-2 gap-3">
      <label>
        Latitude
        <input
          name="lat"
          type="number"
          step="any"
          required
          defaultValue="16.3067"
        />
      </label>
      <label>
        Longitude
        <input
          name="lng"
          type="number"
          step="any"
          required
          defaultValue="80.4365"
        />
      </label>
    </div>
  );
  const alert = error && (
    <p role="alert" className="text-red-700">
      {error}
    </p>
  );
  if (!token)
    return (
      <main className="login">
        <aside>
          {brand}
          <div>
            <small>DELIVERY OPERATIONS</small>
            <h1>
              From kitchen
              <br />
              to doorstep.
            </h1>
            <p>Follow every handoff in real time.</p>
          </div>
          <svg viewBox="0 0 550 185" aria-hidden="true">
            <path
              d="M0 135 H105 Q130 135 130 110 V65 Q130 40 155 40 H245 Q270 40 270 65 V120 Q270 145 295 145 H388 Q410 145 410 123 V48 Q410 26 435 26 H550"
              fill="none"
              stroke="white"
              strokeWidth="4"
              strokeDasharray="9 9"
            />
            <circle cx="130" cy="90" r="13" fill="#ffcc6f" />
            <circle cx="410" cy="72" r="13" fill="#ffcc6f" />
          </svg>
          <Bike className="bike" />
        </aside>
        <form
          onSubmit={(e) => {
            e.preventDefault();
            const d = new FormData(e.currentTarget);
            act(async () => {
              const a = await api(register ? "/auth/register" : "/auth/login", {
                email: d.get("email"),
                password: d.get("password"),
                ...(register
                  ? {
                      role,
                      name: d.get("name") || "Restaurant",
                      location: role === "RESTAURANT" ? coords(d) : null,
                    }
                  : {}),
              });
              user(await api("/auth/me", undefined, undefined, a.access_token));
              setToken(a.access_token);
            });
          }}
        >
          <h2>{register ? "Create account" : "Welcome back"}</h2>
          <p>
            {register
              ? "Choose your role to get started."
              : "Sign in to your Tomato Live workspace."}
          </p>
          {register && (
            <>
              <select
                aria-label="Role"
                onChange={(e) => choose(e.target.value)}
                value={role}
              >
                {["CUSTOMER", "RESTAURANT", "RIDER"].map((r) => (
                  <option key={r}>{r}</option>
                ))}
              </select>
              {role === "RESTAURANT" && (
                <>
                  <input placeholder="Restaurant name" name="name" required />
                  {fields}
                </>
              )}
            </>
          )}
          <label>
            Email address
            <input
              required
              type="email"
              name="email"
              placeholder="you@example.com"
            />
          </label>
          <label>
            Password
            <input
              required
              type="password"
              name="password"
              minLength={10}
              placeholder="At least 10 characters"
            />
          </label>
          {alert}
          <button disabled={busy}>
            {busy ? "Please wait…" : register ? "Create account" : "Sign in"}
            <ArrowRight size={18} />
          </button>
          <button
            type="button"
            className="secondary"
            onClick={() => {
              reg(!register);
              err("");
            }}
          >
            {register ? "Back to sign in" : "Create an account"}
          </button>
        </form>
      </main>
    );
  const action = (o: Row, s: string) => (
    <button
      disabled={busy}
      onClick={() =>
        act(() => api("/orders/" + o.id + "/status", { status: s }))
      }
    >
      {s.replace("_", " ")}
    </button>
  );
  return (
    <>
      <header>
        {brand}
        <button className="secondary" onClick={() => location.reload()}>
          <LogOut size={16} /> Sign out
        </button>
      </header>
      <main className="shell">
        <small>{me.role} WORKSPACE</small>
        <h2>
          {admin
            ? "City overview"
            : rider
              ? "My route"
              : customer
                ? "My deliveries"
                : "Kitchen queue"}
        </h2>
        {alert}
        {busy && <p>Updating…</p>}
        {admin && (
          <>
            <div className="tiles">
              {Object.entries(stats)
                .filter(([k]) => !["zones", "reasons"].includes(k))
                .map(([k, v]) => (
                  <section key={k}>
                    {k.replaceAll("_", " ")}
                    <h3>{typeof v === "number" ? +v.toFixed(2) : "—"}</h3>
                  </section>
                ))}
            </div>
            <MapView points={fleet.map((r) => r.location)} />
            <section>
              <h3>Delay alerts</h3>
              {!stats.delayed && "No active delays"}
              {Object.entries(stats.reasons || {}).map(([k, v]) => (
                <p key={k}>
                  {k} · {String(v)}{" "}
                  <progress value={Number(v)} max={stats.delayed} />
                </p>
              ))}
            </section>
          </>
        )}
        <div className="columns">
          <div>
            {customer && (
              <section>
                <h3>New order</h3>
                <form
                  onSubmit={(e) => {
                    e.preventDefault();
                    const d = new FormData(e.currentTarget);
                    act(async () =>
                      select(
                        (
                          await api(
                            "/orders",
                            {
                              restaurant_id: d.get("shop"),
                              total: Number(d.get("total")),
                              delivery: coords(d),
                            },
                            crypto.randomUUID(),
                          )
                        ).id,
                      ),
                    );
                  }}
                >
                  <select name="shop" required>
                    <option value="">Choose restaurant</option>
                    {shops.map((s) => (
                      <option key={s.id} value={s.id}>
                        {s.name} · {s.id.slice(0, 5)}
                      </option>
                    ))}
                  </select>
                  <label>
                    Total in minor units
                    <input required type="number" min="1" name="total" />
                  </label>
                  <p>Delivery address</p>
                  {fields}
                  <button disabled={busy}>Place order</button>
                </form>
              </section>
            )}
            {rider && (
              <section>
                <h3>
                  Capacity · {stats.active_orders} / {stats.capacity}
                </h3>
                <button
                  onClick={() =>
                    act(() =>
                      api(rp + "/availability", {
                        available: !stats.available,
                      }),
                    )
                  }
                >
                  {stats.available ? "Pause offers" : "Resume offers"}
                </button>
                <button className="secondary" onClick={() => shareGPS(!share)}>
                  <MapPin size={16} />
                  {share ? "Stop sharing location" : "Share location"}
                </button>
                <h3>Incoming offers</h3>
                {!offers.length && "No pending offers"}
                {offers.map((f) => (
                  <div key={f.offer_id}>
                    #{f.order_id.slice(0, 8)} ·{" "}
                    {Math.max(
                      0,
                      Math.ceil((Date.parse(f.expires_at) - now) / 1000),
                    )}
                    s
                    {["accept", "reject"].map((s) => (
                      <button
                        key={s}
                        onClick={() =>
                          act(() =>
                            api(rp + "/offers/" + f.offer_id + "/" + s, {}),
                          )
                        }
                      >
                        {s}
                      </button>
                    ))}
                  </div>
                ))}
              </section>
            )}
            <section>
              <h3>{rider ? "Assignments" : "Orders"}</h3>
              {!orders.length && "No orders yet"}
              {orders.map((o) => (
                <article key={o.id}>
                  <b>
                    #{o.id.slice(0, 8)} · {o.total}
                  </b>
                  <small>{o.status}</small>
                  <p>
                    {o.payment_status} ·{" "}
                    {o.assigned_rider_id ? "Rider assigned" : "Unassigned"}
                  </p>
                  {customer ? (
                    <button className="secondary" onClick={() => select(o.id)}>
                      View delivery
                    </button>
                  ) : rider ? (
                    action(o, o.status === "READY" ? "PICKED_UP" : "DELIVERED")
                  ) : (
                    !admin &&
                    o.payment_status === "PAID" &&
                    (o.status === "PLACED"
                      ? action(o, "ACCEPTED")
                      : o.status === "ACCEPTED" && action(o, "READY"))
                  )}
                </article>
              ))}
            </section>
          </div>
          {customer && (
            <section>
              <h3>
                <Route /> Live tracking
              </h3>
              {!live.id ? (
                "Select an order to see its route."
              ) : (
                <>
                  <p>
                    #{id.slice(0, 8)} ·{" "}
                    {live.eta_seconds
                      ? Math.ceil(live.eta_seconds / 60) + " min estimated"
                      : live.status}
                  </p>
                  <MapView
                    points={[
                      live.location,
                      {
                        lat: live.pickup_lat,
                        lng: live.pickup_lng,
                        label: "Kitchen",
                        color: "#26313d",
                      },
                      {
                        lat: live.delivery_lat,
                        lng: live.delivery_lng,
                        label: "Drop-off",
                        color: "#27906b",
                      },
                    ]}
                  />
                  {history.map((h) => (
                    <p key={h.status}>
                      {h.status} · {new Date(h.created_at).toLocaleTimeString()}
                    </p>
                  ))}
                  {demo &&
                    live.payment_status === "UNPAID" &&
                    live.status === "PLACED" && (
                      <button
                        onClick={() => act(() => api("/demo/pay/" + id, {}))}
                      >
                        Simulate payment
                      </button>
                    )}
                  <form
                    onSubmit={(e) => {
                      e.preventDefault();
                      const question = new FormData(e.currentTarget).get(
                        "question",
                      );
                      act(async () => {
                        const b = await api("/support/ask", {
                          order_id: id,
                          question,
                        });
                        say(b.answer + " (" + b.mode + ")");
                      });
                    }}
                  >
                    <input
                      name="question"
                      required
                      placeholder="Where is my order?"
                    />
                    <button>Ask support</button>
                    <p>{answer}</p>
                  </form>
                </>
              )}
            </section>
          )}
        </div>
      </main>
    </>
  );
}
createRoot(document.getElementById("root")!).render(<App />);
