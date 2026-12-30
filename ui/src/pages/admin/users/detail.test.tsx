import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { getUser, grantMembership, listUserMemberships, type UserResponse } from "@/lib/api/users";
import { getConfig } from "@/lib/api/system";
import { listPartitionsIncludingNonMember } from "@/lib/api/partitions";
import { ApiError } from "@/lib/api/client";
import UserDetailPage from "./detail";

vi.mock("@/lib/api/users", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api/users")>("@/lib/api/users");
  return { ...actual, getUser: vi.fn(), grantMembership: vi.fn(), listUserMemberships: vi.fn() };
});
vi.mock("@/lib/api/partitions", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api/partitions")>("@/lib/api/partitions");
  return { ...actual, listPartitionsIncludingNonMember: vi.fn() };
});
vi.mock("@/lib/api/system", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api/system")>("@/lib/api/system");
  return { ...actual, getConfig: vi.fn().mockResolvedValue({ rdb: { default_file_quota: 200 } }) };
});

const getUserMock = vi.mocked(getUser);
const listUserMembershipsMock = vi.mocked(listUserMemberships);
const listPartitionsMock = vi.mocked(listPartitionsIncludingNonMember);
const grantMembershipMock = vi.mocked(grantMembership);

vi.stubGlobal(
  "ResizeObserver",
  class {
    observe() {}
    unobserve() {}
    disconnect() {}
  },
);
Object.defineProperties(Element.prototype, {
  hasPointerCapture: { configurable: true, value: () => false },
  setPointerCapture: { configurable: true, value: () => undefined },
  releasePointerCapture: { configurable: true, value: () => undefined },
  scrollIntoView: { configurable: true, value: () => undefined },
});

function makeUser(): UserResponse {
  return {
    id: 12,
    display_name: "Ada Lovelace",
    external_user_id: "ada",
    email: "ada@example.test",
    is_admin: false,
    file_quota: 10,
    file_count: 2,
    created_at: null,
  };
}

function renderUserDetail(cachedUser = false) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  if (cachedUser) queryClient.setQueryData(["user", "12"], makeUser(), { updatedAt: 0 });
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={["/users/12"]}>
        <Routes>
          <Route path="/users/:id" element={<UserDetailPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("UserDetailPage read errors", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    getUserMock.mockReset();
    listUserMembershipsMock.mockReset().mockResolvedValue({ memberships: [], unavailablePartitions: [] });
    listPartitionsMock.mockReset().mockResolvedValue({ partitions: [] } as never);
    vi.mocked(getConfig).mockResolvedValue({ rdb: { default_file_quota: 200 } } as never);
  });

  it("keeps a retryable service failure distinct from a missing user", async () => {
    getUserMock.mockRejectedValueOnce(new Error("service unavailable")).mockResolvedValueOnce(makeUser());
    const user = userEvent.setup();
    renderUserDetail();

    expect(await screen.findByText("User could not be loaded")).not.toBeNull();
    expect(screen.queryByText("User not found.")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByRole("heading", { name: "Ada Lovelace" })).not.toBeNull();
  });

  it("shows not found only when the API returns 404", async () => {
    getUserMock.mockRejectedValue(new ApiError(404, { detail: "User not found" }));
    renderUserDetail();

    expect(await screen.findByText("User not found.")).not.toBeNull();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  });

  it("keeps a 503 service error retryable instead of reporting a missing user", async () => {
    getUserMock.mockRejectedValue(new ApiError(503, { detail: "Service unavailable" }));
    renderUserDetail();

    expect(await screen.findByText("User could not be loaded")).not.toBeNull();
    expect(screen.queryByText("User not found.")).toBeNull();
    expect(screen.getByRole("button", { name: "Retry" })).not.toBeNull();
  });

  it("does not offer retry when partition access is hidden by permissions", async () => {
    getUserMock.mockResolvedValue(makeUser());
    listUserMembershipsMock.mockResolvedValue({
      memberships: [],
      unavailablePartitions: ["restricted"],
    });
    const user = userEvent.setup();
    renderUserDetail();

    await user.click(await screen.findByRole("tab", { name: "Partitions" }));
    expect(await screen.findByText("Some partition access could not be checked")).not.toBeNull();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  });

  it("disables Grant access when the user's memberships could not be loaded", async () => {
    getUserMock.mockResolvedValue(makeUser());
    listUserMembershipsMock.mockRejectedValueOnce(new Error("service unavailable"));
    listPartitionsMock.mockResolvedValue({
      partitions: [{ partition: "docs", role: "owner" }],
    } as never);
    const user = userEvent.setup();
    renderUserDetail();

    await user.click(await screen.findByRole("tab", { name: "Partitions" }));
    expect(await screen.findByText("Partition access could not be loaded")).not.toBeNull();
    expect((screen.getByRole("button", { name: "Grant access" }) as HTMLButtonElement).disabled).toBe(true);
  });

  it("lets an admin grant access to a partition they aren't a member of", async () => {
    getUserMock.mockResolvedValue(makeUser());
    listPartitionsMock.mockResolvedValue({ partitions: [{ name: "hidden", document_count: 3 }] } as never);
    grantMembershipMock.mockResolvedValue(undefined as never);
    const user = userEvent.setup();
    renderUserDetail();

    await user.click(await screen.findByRole("tab", { name: "Partitions" }));
    await user.click(await screen.findByRole("button", { name: "Grant access" }));
    const dialog = await screen.findByRole("dialog");
    await user.click(within(dialog).getAllByRole("combobox")[0]);
    await user.click(await screen.findByRole("option", { name: "hidden" }));
    await user.click(within(dialog).getByRole("button", { name: "Grant access" }));

    expect(grantMembershipMock).toHaveBeenCalledWith("hidden", 12, "viewer");
    // The admin may have granted themselves access, so the partition list is read again.
    await waitFor(() => expect(listPartitionsMock).toHaveBeenCalledTimes(2));
  });

  it("keeps the loaded user visible and labels the profile stale after refresh fails", async () => {
    getUserMock.mockRejectedValue(new Error("service unavailable"));
    renderUserDetail(true);

    expect(await screen.findByText("User could not be refreshed")).not.toBeNull();
    expect(screen.getByRole("heading", { name: "Ada Lovelace" })).not.toBeNull();
  });

  it("keeps the cached user visible when a background refresh returns 404", async () => {
    getUserMock.mockRejectedValueOnce(new ApiError(404, { detail: "User not found" }));
    renderUserDetail(true);

    expect(await screen.findByText("User could not be refreshed")).not.toBeNull();
    expect(screen.getByRole("heading", { name: "Ada Lovelace" })).not.toBeNull();
    expect(screen.queryByText("User not found.")).toBeNull();
  });
});
