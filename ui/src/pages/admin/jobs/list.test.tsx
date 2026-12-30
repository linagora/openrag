import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { toast } from "sonner";
import { beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cancelTask,
  getQueueInfo,
  listTasks,
  type TaskListItem,
  type TaskOutcome,
  type TaskState,
} from "@/lib/api/jobs";
import { ApiError } from "@/lib/api/client";
import { downloadCsv } from "@/lib/csv";
import { ACTIVE_JOBS_REFETCH_INTERVAL_MS } from "@/lib/jobs-queries";
import JobListPage from "./list";

vi.mock("sonner", () => ({
  toast: {
    success: vi.fn(),
    error: vi.fn(),
  },
}));

const permissions = vi.hoisted(() => ({ isAdmin: true }));
const auth = vi.hoisted(() => ({
  user: { id: 7, is_admin: true },
}));

vi.mock("@/lib/permissions", () => ({
  usePermissions: () => ({
    isAdmin: permissions.isAdmin,
  }),
}));

vi.mock("@/lib/auth", () => ({
  useAuth: () => auth,
}));

vi.mock("@/lib/api/jobs", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api/jobs")>("@/lib/api/jobs");
  return {
    ...actual,
    cancelTask: vi.fn(),
    getQueueInfo: vi.fn(),
    listTasks: vi.fn(),
  };
});

vi.mock("@/lib/csv", () => ({
  downloadCsv: vi.fn(),
}));

const cancelTaskMock = vi.mocked(cancelTask);
const getQueueInfoMock = vi.mocked(getQueueInfo);
const listTasksMock = vi.mocked(listTasks);
const toastErrorMock = vi.mocked(toast.error);
const downloadCsvMock = vi.mocked(downloadCsv);

beforeAll(() => {
  if (!Element.prototype.hasPointerCapture) {
    Element.prototype.hasPointerCapture = () => false;
  }
  if (!Element.prototype.setPointerCapture) {
    Element.prototype.setPointerCapture = () => {};
  }
  if (!Element.prototype.releasePointerCapture) {
    Element.prototype.releasePointerCapture = () => {};
  }
  if (!Element.prototype.scrollIntoView) {
    Element.prototype.scrollIntoView = () => {};
  }
});

const task = (
  task_id: string,
  state: TaskState,
  filename: string,
  partition = "docs",
  timing: {
    created_at?: string;
    duration_ms?: number;
    outcome?: "completed" | "completed_degraded" | "failed" | "cancelled" | "active";
    degraded_stages?: string[];
    error_summary?: string;
    stage_progress?: TaskListItem["stage_progress"];
  } = {},
): TaskListItem => ({
  task_id,
  state,
  details: {
    file_id: task_id,
    partition,
    metadata: { filename },
    user_id: 1,
    ...(timing.degraded_stages ? { degraded_stages: timing.degraded_stages } : {}),
  },
  created_at: timing.created_at,
  duration_ms: timing.duration_ms,
  stage_progress: timing.stage_progress,
  error_summary: timing.error_summary,
  outcome:
    timing.outcome ??
    ({
      QUEUED: "active",
      SERIALIZING: "active",
      COMPLETED: "completed",
      FAILED: "failed",
      CANCELLED: "cancelled",
    } satisfies Record<TaskState, TaskOutcome>)[state],
  url: `/indexer/task/${task_id}`,
});

function renderJobs(cachedTasks?: TaskListItem[]) {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
    },
  });
  if (cachedTasks) {
    queryClient.setQueryData(["tasks", 7, "admin", "all", "unpaged"], { tasks: cachedTasks }, { updatedAt: 0 });
  }

  const rendered = render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter>
        <JobListPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );

  return { ...rendered, queryClient };
}

function queryRefetchInterval(queryClient: QueryClient, queryKey: readonly unknown[]) {
  const query = queryClient.getQueryCache().find({ queryKey, exact: true });
  return (query?.options as { refetchInterval?: number | false } | undefined)?.refetchInterval;
}

describe("JobListPage filters", () => {
  beforeEach(() => {
    permissions.isAdmin = true;
    auth.user = { id: 7, is_admin: true };
    vi.clearAllMocks();
    cancelTaskMock.mockReset();
    getQueueInfoMock.mockReset();
    listTasksMock.mockReset();
    cancelTaskMock.mockResolvedValue({ message: "Cancellation signal sent" });
    getQueueInfoMock.mockResolvedValue({
      workers: { total_slots: 4, pool_size: 2, max_per_actor: 2 },
      tasks: {
        active: 1,
        active_statuses: { QUEUED: 0, SERIALIZING: 1 },
        total_completed: 12,
        total_cancelled: 0,
        total_failed: 1,
      },
    });
    listTasksMock.mockImplementation(async (status?: string) => ({
      tasks:
        status === "FAILED"
          ? [task("failed-task", "FAILED", "failed.pdf")]
          : [
              task("completed-task", "COMPLETED", "completed.pdf"),
              task("failed-task", "FAILED", "failed.pdf"),
            ],
    }));
  });

  it("clears search when switching status tabs", async () => {
    renderJobs();

    expect(await screen.findByText("completed.pdf")).not.toBeNull();
    const search = screen.getByPlaceholderText("Search jobs...") as HTMLInputElement;

    await userEvent.type(search, "completed");
    expect(search.value).toBe("completed");

    await userEvent.click(screen.getByRole("tab", { name: "Failed" }));

    await waitFor(() => expect(search.value).toBe(""));
    expect(await screen.findByText("failed.pdf")).not.toBeNull();
  });

  it("keeps the All tab status label for completed jobs with degraded enrichment", async () => {
    listTasksMock.mockResolvedValue({
      tasks: [
        task("degraded-task", "COMPLETED", "degraded.pdf", "docs", {
          outcome: "completed_degraded",
          degraded_stages: ["caption", "topic_tag"],
        }),
      ],
    });

    renderJobs();

    expect(await screen.findByText("COMPLETED", { selector: "[data-slot='badge']" })).not.toBeNull();
    expect(screen.queryByText("Completed with degradation")).toBeNull();
    expect(screen.queryByText("Caption, Topic tagging")).toBeNull();
  });

  it("shows stage progress for running rows in every tab and lifecycle status for the rest", async () => {
    const activeTask = task("active-task", "SERIALIZING", "active.pdf", "docs", {
      stage_progress: {
        stage_id: "parse",
        stage_label: "Parsing",
        phase: "stage",
        is_currently_running: true,
        elapsed_ms: 4_000,
        freshness: "live",
        history_quality: "complete",
        persisted_through_sequence: 1,
      },
    });
    const completedTask = task("degraded-task", "COMPLETED", "completed.pdf", "docs", {
      outcome: "completed_degraded",
      degraded_stages: ["contextualize"],
      stage_progress: {
        phase: "finalizing",
        last_known_stage_label: "Contextualization",
        freshness: "durable",
        is_currently_running: false,
        history_quality: "complete",
        persisted_through_sequence: 1,
      },
    });
    const queuedTask = task("queued-task", "QUEUED", "queued.pdf");
    listTasksMock.mockImplementation(async (status) => ({
      tasks: status === "active" ? [activeTask] : [activeTask, completedTask, queuedTask],
    }));

    renderJobs();

    expect(await screen.findByText("active.pdf")).not.toBeNull();
    const allTabParsing = screen.getByText("Parsing");
    expect(allTabParsing.closest("[data-slot='badge']")?.textContent).toMatch(/^Parsing · /);
    expect(allTabParsing.closest("tr")?.textContent).toContain("active.pdf");
    expect(screen.queryByText("Active", { selector: "[data-slot='badge']" })).toBeNull();
    expect(screen.getByText("COMPLETED", { selector: "[data-slot='badge']" })).not.toBeNull();
    expect(screen.getByText("QUEUED", { selector: "[data-slot='badge']" })).not.toBeNull();
    expect(screen.queryByText(/Contextualization|Finalizing/)).toBeNull();
    expect(screen.queryByText("Completed with degradation")).toBeNull();
    expect(screen.queryByText("SERIALIZING")).toBeNull();

    await userEvent.click(screen.getByRole("tab", { name: "Active" }));
    const parsing = await screen.findByText("Parsing");
    expect(parsing.closest("[data-slot='badge']")?.textContent).toMatch(/^Parsing · /);
    expect(screen.queryByText("Active", { selector: "[data-slot='badge']" })).toBeNull();
  });

  it("shows, searches, and exports failure reasons for admins", async () => {
    const failedTask = task("failed-task", "FAILED", "failed.pdf", "docs", {
      error_summary: "ValueError: parser failed",
    });
    listTasksMock.mockResolvedValue({
      tasks: [failedTask, task("other-task", "COMPLETED", "other.pdf")],
    });

    renderJobs();

    expect(await screen.findByRole("columnheader", { name: "Failure reason" })).not.toBeNull();
    expect(screen.getByTitle("ValueError: parser failed")).not.toBeNull();

    await userEvent.type(screen.getByPlaceholderText("Search jobs..."), "parser failed");
    await waitFor(() => expect(screen.queryByText("other.pdf")).toBeNull());
    expect(screen.getByText("failed.pdf")).not.toBeNull();

    await userEvent.click(screen.getByRole("button", { name: /export csv/i }));

    const csvColumns = downloadCsvMock.mock.calls[0][1] as Array<{
      header: string;
      value: (row: TaskListItem) => unknown;
    }>;
    const reasonColumn = csvColumns.find((column) => column.header === "failure_reason");
    expect(reasonColumn?.value(failedTask)).toBe("ValueError: parser failed");
  });

  it("does not show or export failure reasons for regular users", async () => {
    permissions.isAdmin = false;
    auth.user = { id: 7, is_admin: false };
    listTasksMock.mockResolvedValue({
      tasks: [
        task("failed-task", "FAILED", "failed.pdf", "docs", {
          error_summary: "ValueError: parser failed",
        }),
      ],
    });

    renderJobs();

    expect(await screen.findByText("failed.pdf")).not.toBeNull();
    expect(screen.queryByRole("columnheader", { name: "Failure reason" })).toBeNull();
    expect(screen.queryByTitle("ValueError: parser failed")).toBeNull();

    await userEvent.click(screen.getByRole("button", { name: /export csv/i }));
    expect(downloadCsvMock.mock.calls[0][1]).not.toEqual(
      expect.arrayContaining([expect.objectContaining({ header: "failure_reason" })]),
    );
  });

  it("scopes its queries by account and authorization role and polls them itself", async () => {
    const { queryClient } = renderJobs();

    await screen.findByText("completed.pdf");

    const queryKeys = queryClient
      .getQueryCache()
      .findAll()
      .map((query) => query.queryKey);

    expect(queryKeys).toContainEqual(["tasks", 7, "admin", "all", "unpaged"]);
    expect(queryKeys).toContainEqual(["queue-info", 7, "admin"]);
    expect(queryRefetchInterval(queryClient, ["tasks", 7, "admin", "all", "unpaged"])).toBe(5_000);
    expect(queryRefetchInterval(queryClient, ["queue-info", 7, "admin"])).toBe(5_000);
  });

  it("polls the active jobs list frequently enough to show stage changes", async () => {
    const parsing = task("polling-task", "SERIALIZING", "polling.pdf", "docs", {
      stage_progress: {
        stage_id: "parse",
        stage_label: "Parsing",
        phase: "stage",
        is_currently_running: true,
        elapsed_ms: 4_000,
        freshness: "live",
        history_quality: "complete",
        persisted_through_sequence: 1,
      },
    });
    const embedding = task("polling-task", "SERIALIZING", "polling.pdf", "docs", {
      stage_progress: {
        stage_id: "embed",
        stage_label: "Embedding",
        phase: "stage",
        is_currently_running: true,
        elapsed_ms: 2_000,
        freshness: "live",
        history_quality: "complete",
        persisted_through_sequence: 3,
      },
    });
    let activePollCount = 0;
    listTasksMock.mockImplementation(async (status) => {
      if (status !== "active") return { tasks: [task("completed", "COMPLETED", "completed.pdf")] };
      activePollCount += 1;
      return {
        tasks: [activePollCount === 1 ? parsing : embedding],
        pagination: {
          offset: 0,
          limit: 10,
          total: 1,
          has_more: false,
          available_partitions: ["docs"],
        },
      };
    });

    const { queryClient } = renderJobs();

    expect(await screen.findByText("completed.pdf")).not.toBeNull();
    await userEvent.click(screen.getByRole("tab", { name: "Active" }));
    const parsingTime = await screen.findByText("<5s");
    expect(parsingTime.closest("[data-slot='badge']")?.textContent).toBe("Parsing · <5s");
    expect(screen.queryByText("Active", { selector: "[data-slot='badge']" })).toBeNull();

    await waitFor(() => {
      expect(
        queryRefetchInterval(queryClient, ["tasks", 7, "admin", "active", { limit: 10, offset: 0 }]),
      ).toBe(ACTIVE_JOBS_REFETCH_INTERVAL_MS);
    }, { timeout: 2_500 });
    const embeddingLabel = await screen.findByText("Embedding", {}, { timeout: 7_000 });
    expect(embeddingLabel.closest("[data-slot='badge']")?.textContent).toBe("Embedding · <5s");
  }, 10_000);

  it("waits for a stage update when an active task has no stage data, in every tab", async () => {
    const runningTask = task("unknown-stage", "SERIALIZING", "unknown.pdf");
    listTasksMock.mockImplementation(async (status) => status === "active"
      ? {
          tasks: [runningTask],
          pagination: {
            offset: 0,
            limit: 10,
            total: 1,
            has_more: false,
            available_partitions: ["docs"],
          },
        }
      : { tasks: [runningTask, task("completed", "COMPLETED", "completed.pdf")] });

    renderJobs();

    await screen.findByText("completed.pdf");
    const allTabWaiting = screen.getByText("Waiting for stage update…");
    expect(allTabWaiting.closest("tr")?.textContent).toContain("unknown.pdf");
    expect(screen.queryByText("Active", { selector: "[data-slot='badge']" })).toBeNull();

    await userEvent.click(screen.getByRole("tab", { name: "Active" }));
    expect(await screen.findByText("Waiting for stage update…")).not.toBeNull();
    expect(screen.queryByText("Active", { selector: "[data-slot='badge']" })).toBeNull();
  });

  it("uses a known stage ID when the API omits its label", async () => {
    listTasksMock.mockResolvedValue({
      tasks: [
        task("parsing-without-label", "SERIALIZING", "parsing.pdf", "docs", {
          stage_progress: {
            stage_id: "parse",
            phase: "stage",
            is_currently_running: true,
            elapsed_ms: 4_000,
            freshness: "live",
            history_quality: "complete",
            persisted_through_sequence: 1,
          },
        }),
      ],
    });

    renderJobs();

    await userEvent.click(screen.getByRole("tab", { name: "Active" }));
    const parsing = await screen.findByText("Parsing");
    const badge = parsing.closest("[data-slot='badge']");
    expect(badge?.textContent).toBe("Parsing · <5s");
    expect(badge?.className).toContain("bg-amber-100");
  });

  it("bulk-cancels only selected active jobs", async () => {
    listTasksMock.mockResolvedValue({
      tasks: [
        task("queued-task", "QUEUED", "queued.pdf"),
        task("completed-task", "COMPLETED", "completed.pdf"),
      ],
    });

    renderJobs();

    expect(await screen.findByText("queued.pdf")).not.toBeNull();
    expect(screen.getByText("completed.pdf")).not.toBeNull();

    const rowCheckboxes = screen.getAllByRole("checkbox", { name: /select row/i });
    expect(rowCheckboxes[0].hasAttribute("disabled")).toBe(false);
    expect(rowCheckboxes[1].hasAttribute("disabled")).toBe(true);

    await userEvent.click(screen.getByRole("checkbox", { name: /select visible rows/i }));
    expect(screen.getByText("1 selected")).not.toBeNull();

    await userEvent.click(screen.getByRole("button", { name: /cancel selected/i }));
    await userEvent.click(screen.getByRole("button", { name: /confirm/i }));

    await waitFor(() => expect(cancelTaskMock).toHaveBeenCalledWith("queued-task"));
    expect(cancelTaskMock).not.toHaveBeenCalledWith("completed-task");
  });

  it("rechecks selected jobs before bulk cancelling", async () => {
    let tasks = [task("queued-task", "QUEUED", "queued.pdf")];
    listTasksMock.mockImplementation(async () => ({ tasks }));

    renderJobs();

    expect(await screen.findByText("queued.pdf")).not.toBeNull();

    await userEvent.click(screen.getByRole("checkbox", { name: /select row/i }));
    expect(screen.getByText("1 selected")).not.toBeNull();

    tasks = [task("queued-task", "COMPLETED", "queued.pdf")];

    await userEvent.click(screen.getByRole("button", { name: /cancel selected/i }));
    await userEvent.click(screen.getByRole("button", { name: /confirm/i }));

    await waitFor(() => expect(toastErrorMock).toHaveBeenCalledWith("1 task(s) were no longer active"));
    expect(cancelTaskMock).not.toHaveBeenCalled();
  });

  it("clears selected jobs when the search changes", async () => {
    listTasksMock.mockResolvedValue({
      tasks: [task("queued-task", "QUEUED", "queued.pdf"), task("other-task", "QUEUED", "other.pdf")],
    });

    renderJobs();

    expect(await screen.findByText("queued.pdf")).not.toBeNull();

    await userEvent.click(screen.getAllByRole("checkbox", { name: /select row/i })[0]);
    expect(screen.getByText("1 selected")).not.toBeNull();

    await userEvent.type(screen.getByPlaceholderText("Search jobs..."), "other");

    await waitFor(() => expect(screen.queryByText("1 selected")).toBeNull());
  });

  it("filters jobs by partition and exports the filtered rows", async () => {
    listTasksMock.mockResolvedValue({
      tasks: [
        task("docs-task", "COMPLETED", "docs.pdf", "docs"),
        task("archive-task", "FAILED", "archive.pdf", "archive", {
          created_at: "2026-07-20T08:00:00Z",
          duration_ms: 65_000,
        }),
        task("all-named-task", "COMPLETED", "all-named.pdf", "__all__"),
      ],
    });

    renderJobs();

    expect(await screen.findByText("docs.pdf")).not.toBeNull();
    await userEvent.click(screen.getByRole("combobox", { name: /filter jobs by partition/i }));
    await userEvent.click(await screen.findByRole("option", { name: "archive" }));

    expect(screen.queryByText("docs.pdf")).toBeNull();
    expect(screen.getByText("archive.pdf")).not.toBeNull();

    await userEvent.click(screen.getByRole("button", { name: /export csv/i }));

    expect(downloadCsvMock).toHaveBeenCalledWith(
      "openrag-jobs.csv",
      expect.arrayContaining([
        expect.objectContaining({ header: "created_at" }),
        expect.objectContaining({ header: "duration_ms" }),
      ]),
      [expect.objectContaining({ task_id: "archive-task" })],
    );

    await userEvent.click(screen.getByRole("combobox", { name: /filter jobs by partition/i }));
    await userEvent.click(await screen.findByRole("option", { name: "__all__" }));

    expect(screen.queryByText("docs.pdf")).toBeNull();
    expect(screen.queryByText("archive.pdf")).toBeNull();
    expect(screen.getByText("all-named.pdf")).not.toBeNull();

    await userEvent.click(screen.getByRole("button", { name: /export csv/i }));

    expect(downloadCsvMock).toHaveBeenLastCalledWith(
      "openrag-jobs.csv",
      expect.any(Array),
      [expect.objectContaining({ task_id: "all-named-task" })],
    );

    await userEvent.click(screen.getByRole("tab", { name: "Failed" }));
    await waitFor(() => expect(screen.getByText("docs.pdf")).not.toBeNull());
  });

  it("exports degraded outcomes and stages", async () => {
    const degradedTask = task("degraded-task", "COMPLETED", "degraded.pdf", "docs", {
      outcome: "completed_degraded",
      degraded_stages: ["caption", "topic_tag"],
    });
    listTasksMock.mockResolvedValue({ tasks: [degradedTask] });

    renderJobs();

    expect(await screen.findByText("degraded.pdf")).not.toBeNull();
    await userEvent.click(screen.getByRole("button", { name: /export csv/i }));

    const columns = downloadCsvMock.mock.calls[0][1] as Array<{
      header: string;
      value: (row: TaskListItem) => unknown;
    }>;
    const exported = Object.fromEntries(columns.map((column) => [column.header, column.value(degradedTask)]));
    expect(exported).toMatchObject({
      outcome: "completed_degraded",
      degraded_stages: "caption,topic_tag",
    });
  });

  it("reports CSV download failures", async () => {
    downloadCsvMock.mockImplementationOnce(() => {
      throw new Error("downloads unavailable");
    });
    renderJobs();

    expect(await screen.findByText("completed.pdf")).not.toBeNull();
    await userEvent.click(screen.getByRole("button", { name: /export csv/i }));

    expect(toastErrorMock).toHaveBeenCalledWith("CSV export failed: downloads unavailable");
  });

  it("keeps long job values constrained while exposing full names", async () => {
    const longTaskId = "task-" + "1234567890".repeat(5);
    const longFilename = "benchmark-run-with-a-very-long-document-name-that-should-not-stretch-the-table.pdf";
    const longPartition = "benchmark-partition-with-a-very-long-name-for-regression-testing";
    listTasksMock.mockResolvedValue({
      tasks: [task(longTaskId, "COMPLETED", longFilename, longPartition)],
    });

    renderJobs();

    expect(await screen.findByTitle(longTaskId)).not.toBeNull();
    expect(screen.getByTitle(longFilename).className).toContain("truncate");
    expect(screen.getByTitle(longPartition).className).toContain("truncate");
  });

  it("shows task creation time and duration", async () => {
    const createdAt = "2026-07-20T08:00:00+00:00";
    listTasksMock.mockResolvedValue({
      tasks: [task("timed-task", "COMPLETED", "timed.pdf", "docs", { created_at: createdAt, duration_ms: 65_000 })],
    });

    renderJobs();

    expect((await screen.findByTitle(createdAt)).textContent).toBe(new Date(createdAt).toLocaleString());
    expect(screen.getByText("1m 5s")).not.toBeNull();
  });

  it("sorts jobs by file and creation time", async () => {
    listTasksMock.mockResolvedValue({
      tasks: [
        task("zeta-task", "COMPLETED", "zeta.pdf", "docs", {
          created_at: "2026-07-20T08:00:00+00:00",
          duration_ms: 2000,
        }),
        task("alpha-task", "COMPLETED", "alpha.pdf", "docs", {
          created_at: "2026-07-20T09:00:00+00:00",
          duration_ms: 1000,
        }),
      ],
    });

    renderJobs();

    expect(await screen.findByText("zeta.pdf")).not.toBeNull();

    await userEvent.click(screen.getByRole("button", { name: "File" }));
    expect(screen.getAllByRole("row")[1].textContent).toContain("alpha.pdf");

    await userEvent.click(screen.getByRole("button", { name: "Created" }));
    expect(screen.getAllByRole("row")[1].textContent).toContain("zeta.pdf");
  });

  it("shows queue and worker pressure from the backend", async () => {
    getQueueInfoMock.mockResolvedValue({
      workers: { total_slots: 2, pool_size: 1, max_per_actor: 2 },
      tasks: {
        active: 4,
        active_statuses: { QUEUED: 2, SERIALIZING: 2 },
        total_completed: 20,
        total_cancelled: 0,
        total_failed: 1,
      },
    });

    renderJobs();

    expect(await screen.findByLabelText("Queue pressure")).not.toBeNull();
    expect(screen.getByText("Saturated")).not.toBeNull();
    expect(screen.getByText("Queued 2")).not.toBeNull();
    expect(screen.getByText("Running 2/2")).not.toBeNull();
    expect(screen.getByText("Workers 1 x 2")).not.toBeNull();
  });

  it("shows task counts without guessing worker capacity", async () => {
    getQueueInfoMock.mockResolvedValue({
      workers: { total_slots: null, pool_size: null, max_per_actor: null },
      tasks: {
        active: 4,
        active_statuses: { QUEUED: 2, SERIALIZING: 2 },
        total_completed: 0,
        total_cancelled: 0,
        total_failed: 0,
      },
    });

    renderJobs();

    expect(await screen.findByText("Running 2")).not.toBeNull();
    expect(screen.getByText("Queued 2")).not.toBeNull();
    expect(screen.getByText("Busy")).not.toBeNull();
    expect(screen.queryByText(/^Workers /)).toBeNull();
  });

  it("handles unavailable queue information", async () => {
    getQueueInfoMock
      .mockRejectedValueOnce(new Error("queue unavailable"))
      .mockResolvedValueOnce({
        workers: { total_slots: 2, pool_size: 1, max_per_actor: 2 },
        tasks: {
          active: 0,
          active_statuses: { QUEUED: 0, SERIALIZING: 0 },
          total_completed: 20,
          total_cancelled: 0,
          total_failed: 1,
        },
      });

    const user = userEvent.setup();
    renderJobs();

    expect(await screen.findByText("Queue unavailable")).not.toBeNull();
    await user.click(screen.getByRole("button", { name: "Retry queue information" }));
    expect(await screen.findByLabelText("Queue pressure")).not.toBeNull();
    expect(await screen.findByText("completed.pdf")).not.toBeNull();
  });

  it("keeps cached jobs visible and marks them stale after refresh fails", async () => {
    listTasksMock.mockRejectedValue(new Error("service unavailable"));
    renderJobs([task("cached-task", "COMPLETED", "cached.pdf")]);

    expect(await screen.findByText(/Showing previously loaded jobs/)).not.toBeNull();
    expect(screen.getByText("cached.pdf")).not.toBeNull();
    expect(screen.queryByText("Jobs could not be loaded")).toBeNull();
  });

  it("shows a retryable task-load failure instead of an empty jobs table", async () => {
    listTasksMock.mockRejectedValueOnce(new Error("network unavailable")).mockResolvedValueOnce({
      tasks: [task("recovered-task", "COMPLETED", "recovered.pdf")],
    });
    const user = userEvent.setup();
    renderJobs();

    expect(await screen.findByText("Jobs could not be loaded")).not.toBeNull();
    expect(screen.queryByText("No results.")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("recovered.pdf")).not.toBeNull();
  });

  it("does not fetch admin-only queue information for non-admin users", async () => {
    permissions.isAdmin = false;
    auth.user = { id: 7, is_admin: false };

    renderJobs();

    expect(await screen.findByText("completed.pdf")).not.toBeNull();
    expect(screen.queryByLabelText("Queue pressure")).toBeNull();
    expect(screen.queryByText("Queue unavailable")).toBeNull();
    expect(getQueueInfoMock).not.toHaveBeenCalled();

    const initialTaskRequests = listTasksMock.mock.calls.length;
    await userEvent.click(screen.getByRole("button", { name: "Refresh jobs" }));

    await waitFor(() => expect(listTasksMock.mock.calls.length).toBeGreaterThan(initialTaskRequests));
    expect(getQueueInfoMock).not.toHaveBeenCalled();
  });
});

describe("JobListPage stage progress", () => {
  beforeEach(() => {
    permissions.isAdmin = true;
    auth.user = { id: 7, is_admin: true };
    vi.clearAllMocks();
    getQueueInfoMock.mockResolvedValue({
      workers: { total_slots: 4, pool_size: 2, max_per_actor: 2 },
      tasks: {
        active: 2,
        active_statuses: { QUEUED: 0, SERIALIZING: 2 },
        total_completed: 0,
        total_cancelled: 0,
        total_failed: 0,
      },
    });
    listTasksMock.mockResolvedValue({
      tasks: [
        task("later-embed", "SERIALIZING", "later.pdf", "docs", {
          stage_progress: {
            stage_id: "embed",
            stage_label: "Embedding",
            phase: "stage",
            is_currently_running: true,
            elapsed_ms: 10_000,
            freshness: "live",
            history_quality: "pending_persistence",
            persisted_through_sequence: 1,
          },
        }),
        task("earlier-parse", "SERIALIZING", "earlier.pdf", "docs", {
          stage_progress: {
            stage_id: "parse",
            stage_label: "Parsing",
            phase: "stage",
            is_currently_running: true,
            elapsed_ms: 4_000,
            freshness: "live",
            history_quality: "pending_persistence",
            persisted_through_sequence: 1,
          },
        }),
      ],
    });
  });

  it("shows stage progress under State without adding a column", async () => {
    renderJobs();

    await userEvent.click(screen.getByRole("tab", { name: "Active" }));

    const laterTime = await screen.findByText("10s");
    const earlierTime = screen.getByText("<5s");
    const later = laterTime.closest("[data-slot='badge']")!;
    const earlier = earlierTime.closest("[data-slot='badge']")!;
    const stateHeader = screen.getByRole("columnheader", { name: "State" });
    const stateColumnIndex = Array.from(stateHeader.parentElement!.children).indexOf(stateHeader);
    expect(screen.queryByRole("columnheader", { name: "Indexing stage" })).toBeNull();
    expect(later.closest("td")).toBe(later.closest("tr")!.children[stateColumnIndex]);
    expect(earlier.closest("td")).toBe(earlier.closest("tr")!.children[stateColumnIndex]);
    expect(later.className).toContain("bg-emerald-100");
    expect(earlier.className).toContain("bg-amber-100");
    expect(later.closest("tr")?.textContent).not.toContain("SERIALIZING");
    expect(earlier.closest("tr")?.textContent).not.toContain("SERIALIZING");
    expect(later.closest("tr")!.compareDocumentPosition(earlier.closest("tr")!)).toBe(Node.DOCUMENT_POSITION_FOLLOWING);
    expect(screen.getAllByText("Saving history")).toHaveLength(2);
    expect(screen.queryByText("Active", { selector: "[data-slot='badge']" })).toBeNull();
  }, 10_000);

  it("includes time since the backend elapsed sample when opening the Active Jobs page", async () => {
    listTasksMock.mockResolvedValue({
      tasks: [
        task("resumed-timer", "SERIALIZING", "resumed.pdf", "docs", {
          stage_progress: {
            stage_id: "parse",
            stage_label: "Parsing",
            phase: "stage",
            is_currently_running: true,
            elapsed_ms: 10_000,
            elapsed_sampled_at: new Date(Date.now() - 20_000).toISOString(),
            freshness: "live",
            history_quality: "complete",
            persisted_through_sequence: 1,
          },
        }),
      ],
    });

    renderJobs();

    await userEvent.click(screen.getByRole("tab", { name: "Active" }));
    expect(await screen.findByText("30s")).not.toBeNull();
  });

  it("shows an actual page extraction count within the Parsing state", async () => {
    listTasksMock.mockResolvedValue({
      tasks: [
        task("parsing-pages", "SERIALIZING", "renault.pdf", "docs", {
          stage_progress: {
            stage_id: "parse",
            stage_label: "Parsing",
            current_substage_id: "parse.text",
            current_substage_label: "Extracting page text",
            current_substage_progress: 42,
            current_substage_total: 578,
            phase: "stage",
            is_currently_running: true,
            elapsed_ms: 12_000,
            freshness: "live",
            history_quality: "pending_persistence",
            persisted_through_sequence: 1,
          },
        }),
      ],
    });

    renderJobs();

    await userEvent.click(screen.getByRole("tab", { name: "Active" }));
    const progress = await screen.findByText("Parsing · Extracting page text (42/578)");
    expect(progress.closest("[data-slot='badge']")?.className).toContain("bg-amber-100");
    expect(screen.getByText("12s")).not.toBeNull();
    expect(screen.queryByRole("columnheader", { name: "Indexing stage" })).toBeNull();
  });

  it("shows a durable parser checkpoint with unconfirmed status and no running timer", async () => {
    listTasksMock.mockResolvedValue({
      tasks: [
        task("stale-parsing", "SERIALIZING", "stale-renault.pdf", "docs", {
          stage_progress: {
            stage_id: "parse",
            stage_label: "Parsing",
            last_known_stage_id: "parse",
            last_known_stage_label: "Parsing",
            current_substage_id: "parse.text",
            current_substage_label: "Extracting page text",
            current_substage_progress: 42,
            current_substage_total: 578,
            phase: "stage",
            is_currently_running: false,
            elapsed_ms: null,
            freshness: "durable",
            history_quality: "incomplete",
            persisted_through_sequence: 1,
          },
        }),
      ],
    });

    renderJobs();

    await userEvent.click(screen.getByRole("tab", { name: "Active" }));
    expect(await screen.findByText("Parsing · Extracting page text (42/578) · Status unconfirmed")).not.toBeNull();
    expect(screen.queryByText("<5s")).toBeNull();
    expect(screen.queryByText("12s")).toBeNull();
  });

  it("labels a durable finalizing phase as status unconfirmed", async () => {
    listTasksMock.mockResolvedValue({
      tasks: [
        task("stale-finalizer", "SERIALIZING", "stale.pdf", "docs", {
          stage_progress: {
            phase: "finalizing",
            position_score: 7000,
            is_currently_running: false,
            freshness: "durable",
            history_quality: "unknown",
            persisted_through_sequence: 4,
          },
        }),
      ],
    });

    renderJobs();

    await userEvent.click(screen.getByRole("tab", { name: "Active" }));
    expect(await screen.findByText("Finalizing · Status unconfirmed")).not.toBeNull();
    expect(screen.queryByText("Active", { selector: "[data-slot='badge']" })).toBeNull();
  });

  it("labels a confirmed interrupted stage in the jobs table", async () => {
    listTasksMock.mockResolvedValue({
      tasks: [
        task("interrupted", "FAILED", "interrupted.pdf", "docs", {
          stage_progress: {
            freshness: "durable",
            history_quality: "incomplete",
            is_currently_running: false,
            current_invocation_id: "invocation-1",
            interrupted_invocation_id: "invocation-1",
            last_known_stage_label: "Embedding",
            persisted_through_sequence: 1,
          },
        }),
      ],
    });

    renderJobs();

    expect(await screen.findByText("FAILED", { selector: "[data-slot='badge']" })).not.toBeNull();
    expect(screen.queryByText("Interrupted: Embedding")).toBeNull();
  });

  it("shows a durable active stage as unconfirmed until live worker evidence arrives", async () => {
    listTasksMock.mockResolvedValue({
      tasks: [
        task("stale-running", "SERIALIZING", "stale.pdf", "docs", {
          stage_progress: {
            freshness: "durable",
            history_quality: "unknown",
            is_currently_running: true,
            current_invocation_id: "invocation-1",
            last_known_stage_label: "Embedding",
            persisted_through_sequence: 1,
          },
        }),
      ],
    });

    renderJobs();

    await userEvent.click(screen.getByRole("tab", { name: "Active" }));
    const unconfirmed = await screen.findByText("Embedding · Status unconfirmed");
    expect(unconfirmed.closest("[data-slot='badge']")?.className).toContain("bg-emerald-100");
    expect(screen.queryByText("<5s")).toBeNull();
  });

  it("uses server pagination for active tasks while preserving the global stage order", async () => {
    const firstPageTask = task("embed-first", "SERIALIZING", "embed-first.pdf", "docs", {
      stage_progress: {
        stage_id: "embed",
        stage_label: "Embedding",
        phase: "stage",
        position_score: 5000,
        is_currently_running: true,
        freshness: "live",
        history_quality: "pending_persistence",
        persisted_through_sequence: 0,
      },
    });
    const secondPageTask = task("parse-next", "SERIALIZING", "parse-next.pdf", "archive", {
      stage_progress: {
        stage_id: "parse",
        stage_label: "Parsing",
        phase: "stage",
        position_score: 0,
        is_currently_running: true,
        freshness: "live",
        history_quality: "pending_persistence",
        persisted_through_sequence: 0,
      },
    });
    listTasksMock.mockImplementation(async (status, pagination) => {
      if (status !== "active") return { tasks: [] };
      if (pagination?.offset === 0) {
        return {
          tasks: [firstPageTask],
          pagination: {
            offset: 0,
            limit: 10,
            total: 11,
            has_more: true,
            available_partitions: ["archive", "docs"],
          },
        };
      }
      if (pagination?.offset === 10) {
        return {
          tasks: [secondPageTask],
          pagination: {
            offset: 10,
            limit: 10,
            total: 11,
            has_more: false,
            available_partitions: ["archive", "docs"],
          },
        };
      }
      return { tasks: [firstPageTask, secondPageTask] };
    });

    const { queryClient } = renderJobs();
    await userEvent.click(screen.getByRole("tab", { name: "Active" }));

    expect(await screen.findByText("embed-first.pdf")).not.toBeNull();
    expect(screen.getByText("11 jobs")).not.toBeNull();
    expect(screen.getByText("Page 1 of 2")).not.toBeNull();
    expect(screen.getByRole("button", { name: "File" }).hasAttribute("disabled")).toBe(true);

    await userEvent.click(screen.getByRole("checkbox", { name: /select row/i }));
    expect(screen.getByText("1 selected")).not.toBeNull();
    await userEvent.click(screen.getByRole("button", { name: /export csv/i }));
    expect(listTasksMock).toHaveBeenCalledWith("active");
    expect(downloadCsvMock).toHaveBeenCalledWith(
      "openrag-jobs.csv",
      expect.any(Array),
      [firstPageTask, secondPageTask],
    );

    await userEvent.click(screen.getByRole("button", { name: "Next page" }));

    expect(listTasksMock).toHaveBeenCalledWith("active", { limit: 10, offset: 10 });
    await waitFor(() => {
      expect(queryClient.getQueryData(["tasks", 7, "admin", "active", { limit: 10, offset: 10 }])).toMatchObject({
        tasks: [expect.objectContaining({ task_id: "parse-next" })],
      });
    });
    expect(await screen.findByText("parse-next.pdf")).not.toBeNull();
    expect(screen.queryByText("embed-first.pdf")).toBeNull();
    expect(screen.queryByText("1 selected")).toBeNull();

    await userEvent.click(screen.getByRole("combobox", { name: /filter jobs by partition/i }));
    expect(await screen.findByRole("option", { name: "archive" })).not.toBeNull();
  });

  it("falls back to local pagination when an older server omits pagination metadata", async () => {
    const tasks = Array.from({ length: 11 }, (_, index) =>
      task(`queued-${index}`, "QUEUED", `queued-${index}.pdf`),
    );
    listTasksMock.mockImplementation(async (status) => ({ tasks: status === "active" ? tasks : [] }));

    renderJobs();
    await userEvent.click(screen.getByRole("tab", { name: "Active" }));

    expect(await screen.findByText("Page 1 of 2")).not.toBeNull();
    expect(screen.getByText("11 jobs")).not.toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Next page" }));
    expect(await screen.findByText("queued-10.pdf")).not.toBeNull();
  });

  it("falls back to an unpaginated active-task request when the API reports unsupported paging", async () => {
    const activeTasks = Array.from({ length: 11 }, (_, index) =>
      task(`active-${index}`, "SERIALIZING", `active-${index}.pdf`),
    );
    listTasksMock.mockImplementation(async (status, pagination) => {
      if (status === "active" && pagination) {
        throw new ApiError(503, { detail: "[TASK_LIST_PAGINATION_UNAVAILABLE]: older API" });
      }
      return { tasks: status === "active" ? activeTasks : [] };
    });

    renderJobs();
    await userEvent.click(screen.getByRole("tab", { name: "Active" }));

    expect(await screen.findByText("Page 1 of 2")).not.toBeNull();
    expect(listTasksMock).toHaveBeenCalledWith("active", { limit: 10, offset: 0 });
    expect(listTasksMock).toHaveBeenCalledWith("active");
  });
});
