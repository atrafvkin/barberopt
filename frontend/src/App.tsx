import { Fragment, useCallback, useEffect, useState } from "react";
import type { FormEvent } from "react";
import { Link, Navigate, Route, Routes } from "react-router";
import { getSession, LoginError, roles, signIn, signOut } from "./auth";
import type { AccountView, Role } from "./auth";
import Control from "./dikidi/Control";

const roleTitles = {
  owner: "кабинет владельца",
  admin: "кабинет администратора",
  master: "кабинет мастера",
} satisfies Record<Role, string>;

type Session =
  | { status: "loading" | "unavailable" | "signed-out" }
  | { status: "signed-in"; account: AccountView };

function LoginForm({ onLogin }: { onLogin: (account: AccountView) => void }) {
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (pending) return;

    const fields = new FormData(event.currentTarget);
    setError("");
    setPending(true);
    try {
      const account = await signIn(
        String(fields.get("email") ?? "").trim(),
        String(fields.get("password") ?? ""),
      );
      onLogin(account);
    } catch (failure) {
      setError(
        failure instanceof LoginError
          ? failure.message
          : "не удалось войти. повторите попытку",
      );
    } finally {
      setPending(false);
    }
  }

  return (
    <section aria-labelledby="login-title">
      <h1 id="login-title">вход</h1>
      <form onSubmit={submit} aria-busy={pending}>
        <label>
          электронная почта
          <input type="email" name="email" autoComplete="username" required />
        </label>
        <label>
          пароль
          <input type="password" name="password" autoComplete="current-password" required />
        </label>
        <button type="submit" disabled={pending}>
          {pending ? "входим…" : "войти"}
        </button>
        {error && <p className="error" role="alert">{error}</p>}
      </form>
    </section>
  );
}

function Forbidden({ role }: { role: Role }) {
  return (
    <section aria-labelledby="forbidden-title">
      <h1 id="forbidden-title">нет доступа</h1>
      <Link to={`/${role}`} replace>открыть свой кабинет</Link>
    </section>
  );
}

function RoleScreen({
  account,
  role,
  onLogout,
}: {
  account: AccountView;
  role: Role;
  onLogout: () => void;
}) {
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");

  async function logout() {
    if (pending) return;

    setError("");
    setPending(true);
    try {
      await signOut();
      onLogout();
    } catch {
      setError("не удалось завершить сеанс. повторите попытку");
    } finally {
      setPending(false);
    }
  }

  if (role !== account.role) return <Forbidden role={account.role} />;

  return (
    <section aria-labelledby="role-title" aria-busy={pending}>
      <h1 id="role-title">{roleTitles[role]}</h1>
      <p className="account">{account.email}</p>
      {role !== "master" && <p><Link to={`/${role}/dikidi`}>интеграция DIKIDI</Link></p>}
      <button type="button" onClick={logout} disabled={pending}>
        {pending ? "выходим…" : "выйти"}
      </button>
      {error && <p className="error" role="alert">{error}</p>}
    </section>
  );
}

export default function App() {
  const [session, setSession] = useState<Session>({ status: "loading" });
  const [attempt, setAttempt] = useState(0);
  const endSession = useCallback(() => setSession({ status: "signed-out" }), []);

  useEffect(() => {
    const controller = new AbortController();
    getSession(controller.signal)
      .then((account) => {
        if (controller.signal.aborted) return;
        setSession(account ? { status: "signed-in", account } : { status: "signed-out" });
      })
      .catch(() => {
        if (!controller.signal.aborted) {
          setSession({ status: "unavailable" });
        }
      });
    return () => controller.abort();
  }, [attempt]);

  function retry() {
    setSession({ status: "loading" });
    setAttempt((previous) => previous + 1);
  }

  if (session.status === "loading") {
    return <main className="shell"><p role="status">проверяем сессию…</p></main>;
  }

  if (session.status === "unavailable") {
    return (
      <main className="shell">
        <section aria-labelledby="session-error-title">
          <h1 id="session-error-title">не удалось проверить сессию</h1>
          <button type="button" onClick={retry}>повторить</button>
        </section>
      </main>
    );
  }

  const account = session.status === "signed-in" ? session.account : null;

  return (
    <main className="shell">
      <Routes>
        <Route
          path="/login"
          element={account
            ? <Navigate to={`/${account.role}`} replace />
            : <LoginForm onLogin={(signedInAccount) => setSession({
              status: "signed-in",
              account: signedInAccount,
            })} />}
        />
        {roles.map((role) => (
          <Fragment key={role}>
            <Route
              path={`/${role}`}
              element={account
                ? <RoleScreen account={account} role={role} onLogout={endSession} />
                : <Navigate to="/login" replace />}
            />
            <Route
              path={`/${role}/dikidi`}
              element={!account
                ? <Navigate to="/login" replace />
                : account.role === role && role !== "master"
                  ? <Control role={role} onExpired={endSession} />
                  : <Forbidden role={account.role} />}
            />
          </Fragment>
        ))}
        <Route path="*" element={<Navigate to={account ? `/${account.role}` : "/login"} replace />} />
      </Routes>
    </main>
  );
}
