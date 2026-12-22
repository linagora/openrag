import { beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "./client";
import { listPartitionMembers, listPartitionsIncludingNonMember } from "./partitions";
import { listUserMemberships } from "./users";

vi.mock("./partitions", () => ({
  listPartitionsIncludingNonMember: vi.fn(),
  listPartitionMembers: vi.fn(),
}));

const listPartitionsIncludingNonMemberMock = vi.mocked(listPartitionsIncludingNonMember);
const listPartitionMembersMock = vi.mocked(listPartitionMembers);

describe("listUserMemberships", () => {
  beforeEach(() => vi.clearAllMocks());

  it("marks forbidden partitions unavailable but treats removed partitions as absent", async () => {
    listPartitionsIncludingNonMemberMock.mockResolvedValue({
      partitions: [{ name: "visible" }, { name: "restricted" }, { name: "removed" }] as never,
    });
    listPartitionMembersMock.mockImplementation(async (name) => {
      if (name === "restricted") throw new ApiError(403, { detail: "Forbidden" });
      if (name === "removed") throw new ApiError(404, { detail: "Partition not found" });
      return { members: [{ user_id: 7, role: "editor", added_at: null }] as never };
    });

    await expect(listUserMemberships(7)).resolves.toEqual({
      memberships: [{ partition: "visible", role: "editor", added_at: null }],
      unavailablePartitions: ["restricted"],
    });
  });

  it("propagates network and server failures instead of silently omitting memberships", async () => {
    listPartitionsIncludingNonMemberMock.mockResolvedValue({ partitions: [{ name: "visible" }] as never });
    listPartitionMembersMock.mockRejectedValue(new ApiError(503, { detail: "Unavailable" }));

    await expect(listUserMemberships(7)).rejects.toMatchObject({ status: 503 });
  });
});
