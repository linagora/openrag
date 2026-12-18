import { describe, it, expect, afterEach, beforeEach, vi } from "vitest";
import { renderHook, waitFor, act } from "@testing-library/react";
import type { ReactNode } from "react";
import { AuthProvider, useAuth } from "./auth";
import { ApiError } from "./api/client";

// Identity is resolved from /users/info; mock that call.
vi.mock("./api/account", () => ({ getMyInfo: vi.fn() }));
import { getMyInfo, type MyInfo } from "./api/account";

const mockInfo = getMyInfo as unknown as ReturnType<typeof vi.fn>;
const wrapper = ({ children }: { children: ReactNode }) => <AuthProvider>{children}</AuthProvider>;
const fetchMock = vi.fn();

function user(is_admin: boolean): MyInfo {
  return { id: 1, display_name: "Test", is_admin, file_quota: null };
}

beforeEach(() => {
  fetchMock.mockResolvedValue({
    ok: true,
    json: async () => ({ logged_out: false }),
  });
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  localStorage.clear();
  document.cookie = "openrag_chainlit_logout=; Max-Age=0; path=/";
  vi.clearAllMocks();
  vi.unstubAllGlobals();
});

describe("useAuth (token model)", () => {
  it("isAdmin is true when /users/info reports is_admin", async () => {
    mockInfo.mockResolvedValue(user(true));
    const { result } = renderHook(() => useAuth(), { wrapper });
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(result.current.isAuthenticated).toBe(true);
    expect(result.current.isAdmin).toBe(true);
  });

  it("isAdmin is false for a non-admin user", async () => {
    mockInfo.mockResolvedValue(user(false));
    const { result } = renderHook(() => useAuth(), { wrapper });
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(result.current.isAuthenticated).toBe(true);
    expect(result.current.isAdmin).toBe(false);
  });

  it("is unauthenticated when /users/info rejects (no valid token/session)", async () => {
    mockInfo.mockRejectedValue(new Error("401"));
    const { result } = renderHook(() => useAuth(), { wrapper });
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(result.current.isAuthenticated).toBe(false);
    expect(result.current.isAdmin).toBe(false);
  });

  it("loginWithToken stores the token and resolves identity", async () => {
    mockInfo.mockRejectedValueOnce(new Error("401")); // initial probe: not signed in
    const { result } = renderHook(() => useAuth(), { wrapper });
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(result.current.isAuthenticated).toBe(false);

    mockInfo.mockResolvedValueOnce(user(true)); // token accepted
    await act(async () => {
      await result.current.loginWithToken("or-abc123");
    });
    expect(localStorage.getItem("openrag_token")).toBe("or-abc123");
    expect(result.current.isAuthenticated).toBe(true);
    expect(result.current.isAdmin).toBe(true);
  });

  it.each([
    { name: "a 503 response", error: new ApiError(503, { detail: "Service unavailable" }) },
    { name: "a network failure", error: new TypeError("Failed to fetch") },
  ])("keeps the entered token after $name", async ({ error }) => {
    mockInfo.mockRejectedValueOnce(new Error("Not signed in"));
    const { result } = renderHook(() => useAuth(), { wrapper });
    await waitFor(() => expect(result.current.isLoading).toBe(false));

    mockInfo.mockRejectedValueOnce(error);
    await act(async () => {
      await expect(result.current.loginWithToken("or-retryable-token")).rejects.toBe(error);
    });

    expect(localStorage.getItem("openrag_token")).toBe("or-retryable-token");
    expect(result.current.isAuthenticated).toBe(false);
  });

  it("clears a legacy token rejected with 403 Invalid token", async () => {
    mockInfo.mockRejectedValueOnce(new Error("Not signed in"));
    const { result } = renderHook(() => useAuth(), { wrapper });
    await waitFor(() => expect(result.current.isLoading).toBe(false));

    const error = new ApiError(403, { detail: "Invalid token" });
    mockInfo.mockRejectedValueOnce(error);
    await act(async () => {
      await expect(result.current.loginWithToken("or-invalid-token")).rejects.toBe(error);
    });

    expect(localStorage.getItem("openrag_token")).toBeNull();
    expect(result.current.isAuthenticated).toBe(false);
  });

  it("logout clears the token and user", async () => {
    mockInfo.mockResolvedValue(user(true));
    const { result } = renderHook(() => useAuth(), { wrapper });
    await waitFor(() => expect(result.current.isAuthenticated).toBe(true));

    act(() => result.current.logout());
    expect(localStorage.getItem("openrag_token")).toBeNull();
    expect(result.current.isAuthenticated).toBe(false);
  });

  it("logout clears the saved chats", async () => {
    localStorage.setItem("openrag_chat_v2.history:1", "[]");
    mockInfo.mockResolvedValue(user(true));
    const { result } = renderHook(() => useAuth(), { wrapper });
    await waitFor(() => expect(result.current.isAuthenticated).toBe(true));

    act(() => result.current.logout());
    expect(localStorage.getItem("openrag_chat_v2.history:1")).toBeNull();
  });

  it("signs out when another tab signs out, and only then", async () => {
    mockInfo.mockResolvedValue(user(true));
    const { result } = renderHook(() => useAuth(), { wrapper });
    await waitFor(() => expect(result.current.isAuthenticated).toBe(true));

    act(() => {
      window.dispatchEvent(new StorageEvent("storage", { key: "openrag_chat_v2.settings", newValue: "{}" }));
    });
    expect(result.current.isAuthenticated).toBe(true);
    act(() => {
      window.dispatchEvent(new StorageEvent("storage", { key: "openrag_chat_v2.cleared", newValue: "x" }));
    });
    expect(result.current.isAuthenticated).toBe(false);
  });

  it("resolves the user again when another tab stores another token", async () => {
    mockInfo.mockResolvedValue(user(true));
    const { result } = renderHook(() => useAuth(), { wrapper });
    await waitFor(() => expect(result.current.isAdmin).toBe(true));

    mockInfo.mockResolvedValue({ ...user(false), id: 2 });
    act(() => {
      window.dispatchEvent(new StorageEvent("storage", { key: "openrag_token", newValue: "or-other" }));
    });
    await waitFor(() => expect(result.current.user?.id).toBe(2));
    expect(result.current.isAdmin).toBe(false);
  });

  it("logout returns false in token mode (a bearer token is stored)", async () => {
    localStorage.setItem("openrag_token", "or-abc123");
    mockInfo.mockResolvedValue(user(true));
    const { result } = renderHook(() => useAuth(), { wrapper });
    await waitFor(() => expect(result.current.isAuthenticated).toBe(true));

    let wasOidc: boolean | undefined;
    act(() => {
      wasOidc = result.current.logout();
    });
    // Token mode: clearing the local token IS the full logout — no server redirect.
    expect(wasOidc).toBe(false);
    expect(localStorage.getItem("openrag_token")).toBeNull();
    expect(result.current.isAuthenticated).toBe(false);
  });

  it("logout returns true for an OIDC session (no stored token) so the caller revokes it server-side", async () => {
    // No token in localStorage → identity came from the OIDC `openrag_session`
    // cookie, which JS can't clear; the header must hand off to GET /auth/logout.
    mockInfo.mockResolvedValue(user(true));
    const { result } = renderHook(() => useAuth(), { wrapper });
    await waitFor(() => expect(result.current.isAuthenticated).toBe(true));

    let wasOidc: boolean | undefined;
    act(() => {
      wasOidc = result.current.logout();
    });
    expect(wasOidc).toBe(true);
    expect(result.current.isAuthenticated).toBe(false);
  });

  it("clears token auth when Chainlit logout signal is present on load", async () => {
    localStorage.setItem("openrag_token", "or-abc123");
    document.cookie = "openrag_chainlit_logout=1; path=/";
    mockInfo.mockResolvedValue(user(true));

    const { result } = renderHook(() => useAuth(), { wrapper });

    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(localStorage.getItem("openrag_token")).toBeNull();
    expect(result.current.isAuthenticated).toBe(false);
    expect(document.cookie).not.toContain("openrag_chainlit_logout=1");
    expect(mockInfo).not.toHaveBeenCalled();
  });

  it("clears an already-open Admin UI tab after Chainlit logout", async () => {
    localStorage.setItem("openrag_token", "or-abc123");
    mockInfo.mockResolvedValue(user(true));
    const { result } = renderHook(() => useAuth(), { wrapper });
    await waitFor(() => expect(result.current.isAuthenticated).toBe(true));

    document.cookie = "openrag_chainlit_logout=1; path=/";
    await act(async () => {
      window.dispatchEvent(new Event("focus"));
    });

    await waitFor(() => expect(localStorage.getItem("openrag_token")).toBeNull());
    expect(localStorage.getItem("openrag_token")).toBeNull();
    expect(result.current.isAuthenticated).toBe(false);
    expect(document.cookie).not.toContain("openrag_chainlit_logout=1");
  });

  it("a Chainlit logout clears the saved chats too", async () => {
    localStorage.setItem("openrag_token", "or-abc123");
    localStorage.setItem("openrag_chat_v2.history:1", "[]");
    mockInfo.mockResolvedValue(user(true));
    const { result } = renderHook(() => useAuth(), { wrapper });
    await waitFor(() => expect(result.current.isAuthenticated).toBe(true));

    document.cookie = "openrag_chainlit_logout=1; path=/";
    await act(async () => {
      window.dispatchEvent(new Event("focus"));
    });

    await waitFor(() => expect(localStorage.getItem("openrag_chat_v2.history:1")).toBeNull());
  });

  it("clears token auth when the API reports a Chainlit logout signal", async () => {
    localStorage.setItem("openrag_token", "or-abc123");
    fetchMock.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ logged_out: true }),
    });
    mockInfo.mockResolvedValue(user(true));

    const { result } = renderHook(() => useAuth(), { wrapper });

    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(fetchMock).toHaveBeenCalledWith(
      "/auth/chainlit-logout-signal",
      expect.objectContaining({
        credentials: "include",
        headers: expect.objectContaining({ "x-openrag-chainlit-logout-signal": "1" }),
      }),
    );
    expect(localStorage.getItem("openrag_token")).toBeNull();
    expect(result.current.isAuthenticated).toBe(false);
    expect(mockInfo).not.toHaveBeenCalled();
  });
});
