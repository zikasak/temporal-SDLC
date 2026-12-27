import { useEffect, useState, type FormEvent } from "react";
import { errorMessage, failure, readBody } from "./api";

type Account = { login: string; created_at: string; admin: boolean; permissions: string[] };
type Permission = { id: string; label: string; description: string };

function accountRecord(value: unknown): Account {
  if (typeof value !== "object" || value === null || typeof (value as Account).login !== "string" ||
      typeof (value as Account).created_at !== "string" || typeof (value as Account).admin !== "boolean" ||
      !Array.isArray((value as Account).permissions) ||
      !(value as Account).permissions.every((item) => typeof item === "string")) {
    throw new Error("The backend returned an invalid account.");
  }
  return { login: (value as Account).login, created_at: (value as Account).created_at,
    admin: (value as Account).admin,
    permissions: (value as Account).permissions as string[] };
}

function permissionRecord(value: unknown): Permission {
  if (typeof value !== "object" || value === null || typeof (value as Permission).id !== "string" ||
      typeof (value as Permission).label !== "string" ||
      typeof (value as Permission).description !== "string") {
    throw new Error("The backend returned an invalid permission.");
  }
  return { id: (value as Permission).id, label: (value as Permission).label,
    description: (value as Permission).description };
}

async function usersRequest(path: string, init?: RequestInit) {
  const response = await fetch(`/api/auth${path}`, init);
  const body = await readBody(response);
  if (!response.ok) throw new Error(errorMessage(body, response.status));
  return body;
}

async function loadAll(signal: AbortSignal) {
  const [accounts, catalog] = await Promise.all([
    usersRequest("/users", { signal }),
    usersRequest("/permissions", { signal }),
  ]);
  if (!Array.isArray(accounts)) throw new Error("The backend returned an invalid account list.");
  if (!Array.isArray(catalog)) throw new Error("The backend returned an invalid permission list.");
  return { accounts: accounts.map(accountRecord), permissions: catalog.map(permissionRecord) };
}

export default function Users() {
  const [accounts, setAccounts] = useState<Account[] | null>(null);
  const [permissions, setPermissions] = useState<Permission[]>([]);
  const [login, setLogin] = useState("");
  const [password, setPassword] = useState("");
  const [repeated, setRepeated] = useState("");
  const [busy, setBusy] = useState(false);
  const [changing, setChanging] = useState("");
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  useEffect(() => {
    const controller = new AbortController();
    loadAll(controller.signal)
      .then(({ accounts, permissions }) => { setAccounts(accounts); setPermissions(permissions); })
      .catch((caught) => { if (!controller.signal.aborted) setError(failure(caught, "Could not load the accounts.")); });
    return () => controller.abort();
  }, []);

  function replace(account: Account) {
    setAccounts((current) => (current ?? []).map((item) => item.login === account.login ? account : item));
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy) return;
    setNotice("");
    if (password !== repeated) {
      setError("The passwords do not match.");
      return;
    }
    setBusy(true);
    setError("");
    try {
      const created = accountRecord(await usersRequest("/users", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ login, password }),
      }));
      setAccounts((current) => [...(current ?? []), created].sort((a, b) => a.login.localeCompare(b.login)));
      setLogin("");
      setNotice(`${created.login} can now sign in. Share the password with them yourself.`);
    } catch (caught) {
      setError(failure(caught, "Could not create the account."));
    } finally {
      setPassword("");
      setRepeated("");
      setBusy(false);
    }
  }

  async function setAdmin(account: Account, isAdmin: boolean) {
    const key = `admin:${account.login}`;
    if (changing) return;
    setChanging(key);
    setError("");
    setNotice("");
    try {
      replace(accountRecord(await usersRequest(`/users/${encodeURIComponent(account.login)}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ is_admin: isAdmin }),
      })));
      setNotice(isAdmin ? `${account.login} is now an administrator.`
        : `${account.login} is no longer an administrator.`);
    } catch (caught) {
      setError(failure(caught, "Could not change the role."));
    } finally {
      setChanging("");
    }
  }

  async function setPermission(account: Account, permissionId: string, granted: boolean) {
    const key = `permission:${account.login}:${permissionId}`;
    if (changing) return;
    setChanging(key);
    setError("");
    setNotice("");
    const wanted = account.permissions.filter((item) => item !== permissionId);
    if (granted) wanted.push(permissionId);
    try {
      replace(accountRecord(await usersRequest(
        `/users/${encodeURIComponent(account.login)}/permissions`, {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ permissions: wanted }),
        })));
    } catch (caught) {
      setError(failure(caught, "Could not change the permission."));
    } finally {
      setChanging("");
    }
  }

  const adminCount = accounts?.filter((account) => account.admin).length ?? 0;

  return <main className="page-shell">
    <header className="page-heading">
      <h1>Users</h1>
      <p className="page-intro">As an administrator you register accounts, promote or demote
        users to and from administrator, and grant individual permissions. Administrators
        have every permission; the last administrator cannot be demoted.</p>
    </header>
    <section className="github-settings" aria-labelledby="users-title" aria-busy={busy || !accounts}>
      <h2 id="users-title">Register a user</h2>
      <form className="message-form login-form" onSubmit={submit}>
        <label htmlFor="user-login">Email or username</label>
        <input id="user-login" type="text" value={login} autoComplete="off" autoCapitalize="none"
          spellCheck={false} maxLength={254} required disabled={busy}
          onChange={(event) => setLogin(event.target.value)} />
        <label htmlFor="user-password">Password</label>
        <input id="user-password" type="password" value={password} autoComplete="new-password" minLength={8}
          maxLength={1024} required disabled={busy} onChange={(event) => setPassword(event.target.value)} />
        <label htmlFor="user-repeat">Repeat password</label>
        <input id="user-repeat" type="password" value={repeated} autoComplete="new-password"
          maxLength={1024} required disabled={busy} onChange={(event) => setRepeated(event.target.value)} />
        <button type="submit" className="run-button" disabled={busy || !login.trim() || !password || !repeated}>
          {busy ? "Registering…" : "Register user"}
        </button>
      </form>
      {error && <p className="connector-error" role="alert">{error}</p>}
      {notice && <p className="connector-notice" role="status">{notice}</p>}
      {accounts && <ul className="user-list" aria-label="Registered users">
        {accounts.map((account) => {
          const soleAdmin = account.admin && adminCount <= 1;
          return <li key={account.login} className="user-row">
            <div className="user-row-head">
              <strong>{account.login}</strong>
              <span>{account.admin ? "Administrator" : "Member"} · since {new Date(account.created_at).toLocaleDateString()}</span>
              <button type="button" className="workflows-refresh" disabled={!!changing || soleAdmin}
                title={soleAdmin ? "The last administrator cannot be demoted." : undefined}
                onClick={() => void setAdmin(account, !account.admin)}>
                {changing === `admin:${account.login}` ? "Saving…"
                  : account.admin ? "Demote" : "Promote to admin"}
              </button>
            </div>
            {account.admin
              ? <p className="user-permissions-note">Administrators have every permission.</p>
              : <fieldset className="user-permissions">
                  <legend>Permissions</legend>
                  {permissions.map((permission) => {
                    const granted = account.permissions.includes(permission.id);
                    return <label key={permission.id} className="user-permission"
                      title={permission.description}>
                      <input type="checkbox" checked={granted} disabled={!!changing}
                        onChange={(event) => void setPermission(account, permission.id, event.target.checked)} />
                      {permission.label}
                    </label>;
                  })}
                </fieldset>}
          </li>;
        })}
      </ul>}
    </section>
  </main>;
}
