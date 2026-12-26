import {
  createContext,
  useContext,
  useState,
  useCallback,
  useEffect,
  type ReactNode,
} from "react";
import { getMyInfo, type MyInfo } from "./api/account";
import { apiUrl, isTokenRejection, TOKEN_KEY } from "./api/client";
import { CHAT_HISTORY_CLEARED_KEY, clearChatHistory } from "./chat-history";

const CHAINLIT_LOGOUT_COOKIE_NAME = "openrag_chainlit_logout";
const CHAINLIT_LOGOUT_SIGNAL_HEADER = "x-openrag-chainlit-logout-signal";

type ChainlitLogoutSignalResponse = {
  logged_out?: boolean;
};

function hasCookie(name: string): boolean {
  if (typeof document === "undefined") return false;
  return document.cookie.split(";").some((cookie) => cookie.trim().startsWith(`${name}=`));
}

function clearCookie(name: string) {
  if (typeof document === "undefined") return;
  document.cookie = `${name}=; Max-Age=0; path=/; SameSite=Lax`;
}

function consumeLocalChainlitLogoutSignal(): boolean {
  if (!hasCookie(CHAINLIT_LOGOUT_COOKIE_NAME)) return false;
  clearCookie(CHAINLIT_LOGOUT_COOKIE_NAME);
  return true;
}

async function consumeRemoteChainlitLogoutSignal(): Promise<boolean> {
  const response = await fetch(apiUrl("/auth/chainlit-logout-signal"), {
    credentials: "include",
    headers: {
      [CHAINLIT_LOGOUT_SIGNAL_HEADER]: "1",
    },
  });
  if (!response.ok) return false;
  const body = (await response.json()) as ChainlitLogoutSignalResponse;
  return body.logged_out === true;
}

async function consumeChainlitLogoutSignal(): Promise<boolean> {
  if (consumeLocalChainlitLogoutSignal()) return true;
  try {
    return await consumeRemoteChainlitLogoutSignal();
  } catch {
    return false;
  }
}

// Identity comes from the backend, not a decoded token: /users/info resolves the
// current principal from either a stored bearer token (AUTH_MODE=token) or the
// same-origin OIDC session cookie. The capability layer reads `isAdmin` from here.
interface AuthContextType {
  user: MyInfo | null;
  isAuthenticated: boolean;
  isAdmin: boolean;
  isLoading: boolean;
  /** Store a bearer token and resolve identity; rejected tokens are cleared, transient failures remain retryable. */
  loginWithToken: (token: string) => Promise<void>;
  /**
   * Clear local auth state. Returns `true` when this was an OIDC/SSO session
   * (no stored bearer token) — the caller must then redirect to the backend's
   * `/auth/logout` to revoke the httpOnly session cookie, which JS cannot clear.
   */
  logout: () => boolean;
  reload: () => Promise<void>;
}

const AuthContext = createContext<AuthContextType | null>(null);

export function AuthProvider({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<MyInfo | null>(null);
  const [isLoading, setIsLoading] = useState(true);

  const applyExternalLogout = useCallback(async () => {
    if (!(await consumeChainlitLogoutSignal())) return false;
    localStorage.removeItem(TOKEN_KEY);
    clearChatHistory();
    setUser(null);
    return true;
  }, []);

  const load = useCallback(async () => {
    setIsLoading(true);
    try {
      if (await applyExternalLogout()) return;
      setUser(await getMyInfo());
    } catch {
      setUser(null);
    } finally {
      setIsLoading(false);
    }
  }, [applyExternalLogout]);

  useEffect(() => {
    void load();
  }, [load]);

  useEffect(() => {
    const handleFocus = () => {
      void applyExternalLogout();
    };
    const handleVisibilityChange = () => {
      if (!document.hidden) void applyExternalLogout();
    };
    window.addEventListener("focus", handleFocus);
    document.addEventListener("visibilitychange", handleVisibilityChange);
    return () => {
      window.removeEventListener("focus", handleFocus);
      document.removeEventListener("visibilitychange", handleVisibilityChange);
    };
  }, [applyExternalLogout]);

  // Signed out in another tab: its session is gone, and the chats it cleared
  // must not be saved back from here. Sign this tab out too. Signed in with
  // another token there: resolve who this tab is, before it sends anything more.
  useEffect(() => {
    const onStorage = (event: StorageEvent) => {
      if (event.key === CHAT_HISTORY_CLEARED_KEY || event.key === null) setUser(null);
      else if (event.key === TOKEN_KEY) void load();
    };
    window.addEventListener("storage", onStorage);
    return () => window.removeEventListener("storage", onStorage);
  }, [load]);

  const loginWithToken = useCallback(async (token: string) => {
    localStorage.setItem(TOKEN_KEY, token.trim());
    try {
      setUser(await getMyInfo());
    } catch (e) {
      // The API client already clears 401s; token mode uses 403 for "Invalid token".
      if (isTokenRejection(e)) localStorage.removeItem(TOKEN_KEY);
      setUser(null);
      throw e;
    }
  }, []);

  const logout = useCallback(() => {
    // A stored bearer token means token-mode auth: clearing it IS the full
    // logout. With no token, identity came from the OIDC `openrag_session`
    // cookie — signal the caller to hand off to the backend RP-initiated logout
    // so the server revokes the session (and ends the IdP SSO session).
    const wasOidcSession = !localStorage.getItem(TOKEN_KEY);
    localStorage.removeItem(TOKEN_KEY);
    // Saved chats hold document excerpts: they go with the session.
    clearChatHistory();
    setUser(null);
    return wasOidcSession;
  }, []);

  return (
    <AuthContext.Provider
      value={{
        user,
        isAuthenticated: !!user,
        isAdmin: !!user?.is_admin,
        isLoading,
        loginWithToken,
        logout,
        reload: load,
      }}
    >
      {children}
    </AuthContext.Provider>
  );
}

export function useAuth() {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error("useAuth must be used within AuthProvider");
  return ctx;
}
