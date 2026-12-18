import { useState, useEffect, useCallback, useMemo } from "react";
import { useParams, Link } from "react-router-dom";
import { useInfiniteQuery, useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import {
  ArrowLeft,
  ArrowLeftRight,
  Save,
  UserPlus,
  Trash2,
  CheckCircle,
  XCircle,
  Loader2,
  Info,
} from "lucide-react";
import { toast } from "sonner";

import { Button } from "@/components/ui/button";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import { Skeleton } from "@/components/ui/skeleton";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { NewBadge } from "@/components/shared/new-badge";
import { PageHeader } from "@/components/shared/page-header";
import { QueryErrorNotice } from "@/components/shared/query-error-notice";
import { ConfirmDialog } from "@/components/shared/confirm-dialog";
import { ApiError } from "@/lib/api/client";
import { computeEmbedderDrift, driftSignature } from "./embedder-drift";
import { ChangeEmbedderDialog, EmbedderSwapBanner } from "./embedder-swap";
import { useEmbedderSwap } from "./use-embedder-swap";
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import {
  getPartitionConfig,
  updatePartition,
  listPartitions,
  listPartitionMembers,
  listPartitionMemberCandidates,
  removePartitionMember,
  updatePartitionMemberRole,
} from "@/lib/api/partitions";
import type {
  PartitionConfig,
  PartitionMemberCandidate,
  PartitionRole,
} from "@/lib/api/partitions";
import { listPresets } from "@/lib/api/presets";
import {
  listModelEndpoints,
  validateStoredModelEndpoint,
  resolveEmbedderName,
} from "@/lib/api/models";
import { listAllPrompts } from "@/lib/api/prompts";
import type { PromptResponse } from "@/lib/api/prompts";
import {
  PROMPT_DEFAULT_OPTION,
  PROMPT_GROUPS,
  promptOptionToName,
  promptOptionValue,
  promptSelectValue,
} from "@/lib/prompt-meta";
import { usePermissions } from "@/lib/permissions";
import { formatDate, intOr } from "@/lib/utils";
import { MemberPicker } from "./member-picker";
import { candidateLabel, candidateSecondaryLabel } from "./member-candidate";
import { addPartitionMembers } from "./member-batch";
import type { MemberAddFailure } from "./member-batch";
import { WorkspacesTab } from "./workspaces-tab";
import {
  PartitionMemberEmail,
  PartitionMemberIdentity,
} from "./partition-member-identity";
import { describePartitionMember } from "./partition-member";

// The answer prompt is selected on the partition (keyed by prompt type). Mirrors
// the "Final Answer" concern in the prompt library.
const GENERATION_PROMPT_TYPES = PROMPT_GROUPS.find((g) => g.name === "Final Answer")!.types;

// --- General Tab ---

const files = (n: number) => `${n} file${n === 1 ? "" : "s"}`;

/** Interrupts once when a partition's files no longer match its embedder.
 *
 *  The panel below states the same fact permanently, but it only speaks to
 *  someone already looking at it. A swap is silent everywhere else — queries
 *  keep returning results, just ranked in a vector space the files were not
 *  built in — so the one case worth an interruption is the one where results
 *  are already wrong and nobody has been told.
 *
 *  Once per browser session per drift state: re-opening the page does not
 *  nag, but a *new* embedder appearing later does, because the acknowledgement
 *  is keyed on which embedders drifted rather than on the partition alone.
 */
function EmbedderDriftDialog({
  partition,
  drift,
  onReembed,
}: {
  partition: string;
  drift: ReturnType<typeof computeEmbedderDrift>;
  /** Offered when the viewer may start a re-embed; omitted otherwise. */
  onReembed?: () => void;
}) {
  const storageKey = `openrag:embedder-drift:${partition}:${driftSignature(drift)}`;
  const [open, setOpen] = useState(false);

  useEffect(() => {
    if (!drift.hasDrift) return;
    let acknowledged = false;
    try {
      acknowledged = sessionStorage.getItem(storageKey) === "1";
    } catch {
      // Private windows and blocked site data throw on access. Showing the
      // dialog is the safe fallback: a repeated warning beats a silent one.
    }
    // Opening is a reaction to sessionStorage, which React cannot read during render.
    // eslint-disable-next-line react-hooks/set-state-in-effect -- see above
    if (!acknowledged) setOpen(true);
  }, [drift.hasDrift, storageKey]);

  const acknowledge = () => {
    try {
      sessionStorage.setItem(storageKey, "1");
    } catch {
      // Nothing to do — the dialog simply shows again next visit.
    }
    setOpen(false);
  };

  if (!drift.hasDrift) return null;

  return (
    <AlertDialog open={open} onOpenChange={(next) => (next ? setOpen(true) : acknowledge())}>
      <AlertDialogContent>
        <AlertDialogHeader>
          <AlertDialogTitle>Search results in this partition may be wrong</AlertDialogTitle>
          <AlertDialogDescription asChild>
            <div className="space-y-3">
              <p>
                {files(drift.driftedFiles)} in <span className="font-medium">{partition}</span> were
                indexed with a different embedder than the one queries now use. Their vectors were
                produced by another model, so they are searched in a vector space they were not built
                in &mdash; nothing errors, the ranking is just no longer meaningful.
              </p>
              <ul className="space-y-1 text-sm">
                {drift.drifted.map((g) => (
                  <li key={g.id}>
                    <span className="font-mono">{g.key}</span>
                    <span className="text-muted-foreground"> &mdash; {files(g.file_count)}</span>
                  </li>
                ))}
                <li>
                  <span className="font-mono">{drift.current}</span>
                  <span className="text-muted-foreground"> &mdash; used by queries now</span>
                </li>
              </ul>
              <p>Re-embed those files to bring them back in line.</p>
            </div>
          </AlertDialogDescription>
        </AlertDialogHeader>
        <AlertDialogFooter>
          {onReembed ? (
            <>
              <AlertDialogCancel onClick={acknowledge}>Later</AlertDialogCancel>
              <AlertDialogAction
                onClick={() => {
                  acknowledge();
                  onReembed();
                }}
              >
                Re-embed drifted files
              </AlertDialogAction>
            </>
          ) : (
            <AlertDialogAction onClick={acknowledge}>Got it</AlertDialogAction>
          )}
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  );
}

/** What a partition's files were *actually* indexed with, and whether that
 *  still matches the embedder queries use.
 */
function EmbedderProvenance({
  drift,
  onReembed,
}: {
  drift: ReturnType<typeof computeEmbedderDrift>;
  onReembed?: () => void;
}) {
  const { groups, current, hasDrift, driftedFiles: total } = drift;
  if (groups.length === 0) return null;

  // Shown either way: a panel that only appears during an incident is one
  // nobody knows to look for. Drift escalates it rather than adding a new one.
  return (
    <Alert
      className={
        hasDrift
          ? "mt-6 bg-amber-50 border-amber-200 dark:bg-amber-950/30 dark:border-amber-900/60"
          : "mt-6"
      }
    >
      <Info className="h-4 w-4" />
      <AlertTitle>
        {hasDrift ? `${files(total)} were indexed with a different embedder` : "Indexed with"}
      </AlertTitle>
      <AlertDescription>
        {hasDrift && (
          <p className="mb-2">
            Queries embed with <span className="font-medium">{current}</span>, so these files are
            searched in a vector space they were not built in. Re-embed them to bring them back.
          </p>
        )}
        <ul className="space-y-1">
          {groups.map((g) => (
            <li key={g.id} className="text-sm">
              <span className="font-mono">{g.key}</span>
              {g.dimension != null && <span className="text-muted-foreground"> · {g.dimension}-d</span>}
              <span className="text-muted-foreground"> — {files(g.file_count)}</span>
              {g.recorded && !g.drifted && <span className="text-muted-foreground"> · current</span>}
            </li>
          ))}
        </ul>
        {groups.some((g) => !g.recorded) && (
          <p className="mt-2 text-xs text-muted-foreground">
            &ldquo;unrecorded&rdquo; means indexed before OpenRag tracked which embedder ran &mdash; not
            necessarily drifted.
          </p>
        )}
        {hasDrift && onReembed && (
          <Button type="button" variant="outline" size="sm" className="mt-3" onClick={onReembed}>
            Re-embed drifted files
          </Button>
        )}
      </AlertDescription>
    </Alert>
  );
}

function GeneralTab({ partition }: { partition: PartitionConfig }) {
  const queryClient = useQueryClient();
  const { canConfigurePartition, isAdmin } = usePermissions();

  // Saving partition settings is owner-gated (require_partition_owner); the preset
  // and model option lists come from admin-only registries. So non-owners get a
  // read-only form, and the preset/LLM pickers only populate for admins (the
  // registry calls are admin-gated to avoid guaranteed 403s).
  const partitionsQuery = useQuery({ queryKey: ["partitions"], queryFn: listPartitions });
  const callerRole = partitionsQuery.data?.partitions.find((p) => p.partition === partition.name)?.role;
  const canEdit = canConfigurePartition(callerRole);

  const [description, setDescription] = useState(partition.description ?? "");
  const [chatHistoryDepth, setChatHistoryDepth] = useState(String(partition.chat_history_depth));
  const [indexationPreset, setIndexationPreset] = useState(partition.indexation_preset);
  const [retrievalPreset, setRetrievalPreset] = useState(partition.retrieval_preset);
  const [chatLlm, setChatLlm] = useState(partition.chat_llm ?? "__default__");
  // Only carry the generation types this editor manages — a stale key (e.g. a
  // pre-move query_contextualizer) would be rejected by the partition PATCH.
  const initialGenerationPrompts = useMemo(() => {
    const allowed = new Set<string>(GENERATION_PROMPT_TYPES.map((t) => t.value));
    return Object.fromEntries(
      Object.entries(partition.generation_prompt_names ?? {}).filter(([k]) => allowed.has(k)),
    );
  }, [partition.generation_prompt_names]);
  const [generationPrompts, setGenerationPrompts] =
    useState<Record<string, string>>(initialGenerationPrompts);
  const [llmValidated, setLlmValidated] = useState<boolean | null>(
    partition.chat_llm ? null : true,
  );
  const [llmValidating, setLlmValidating] = useState(false);

  // Preset/model registries are admin-only — only fetch them for admins so a
  // non-admin member's view doesn't fire requests the API answers with 403.
  const presetsQuery = useQuery({
    queryKey: ["presets"],
    queryFn: () => listPresets(),
    enabled: isAdmin,
  });
  const { data: presetsData } = presetsQuery;

  const llmEndpointsQuery = useQuery({
    queryKey: ["model-endpoints", "llm"],
    queryFn: () => listModelEndpoints("llm"),
    enabled: isAdmin,
  });
  const { data: llmEndpoints } = llmEndpointsQuery;

  const embedderEndpointsQuery = useQuery({
    queryKey: ["model-endpoints", "embedder"],
    queryFn: () => listModelEndpoints("embedder"),
    enabled: isAdmin,
  });
  const { data: embedderEndpoints } = embedderEndpointsQuery;

  // Computed once and handed to both the panel and the dialog, so a partition
  // can never be flagged in one and clean in the other.
  const embedderDrift = useMemo(
    () =>
      computeEmbedderDrift(partition.embedder, partition.indexed_embedders, embedderEndpoints, partition.dimension),
    [partition.embedder, partition.indexed_embedders, embedderEndpoints, partition.dimension],
  );

  // Moving to another embedder re-embeds the files first. Starting one
  // is owner-gated like any settings change, and picking the target needs the
  // admin-only endpoint registry. `swapTarget` non-null = the dialog is open.
  const { swap: embedderSwap, running: swapRunning } = useEmbedderSwap(partition.name);
  const canSwapEmbedder = canEdit && isAdmin && !swapRunning && (embedderEndpoints?.length ?? 0) > 0;
  const [swapTarget, setSwapTarget] = useState<string | null>(null);
  const currentEmbedderName = resolveEmbedderName(partition.embedder, embedderEndpoints);
  // Repairing drift is a swap onto the embedder the partition already uses: only
  // the files recorded with another model or vector field are redone.
  const reembedDrifted = canSwapEmbedder ? () => setSwapTarget(currentEmbedderName) : undefined;

  const promptsQuery = useQuery({
    queryKey: ["prompts-library"],
    queryFn: () => listAllPrompts(),
    enabled: isAdmin,
  });
  const { data: promptsData } = promptsQuery;
  const optionQueries = [presetsQuery, llmEndpointsQuery, embedderEndpointsQuery, promptsQuery];
  const optionLoading = isAdmin && optionQueries.some((query) => query.isLoading);
  const optionReadFailed = isAdmin && optionQueries.some((query) => query.isError);
  const optionInitialLoadFailed = isAdmin && optionQueries.some((query) => query.isLoadingError);
  const retryOptionReads = () => {
    optionQueries.filter((query) => query.isError).forEach((query) => void query.refetch());
  };
  const promptsByType = (type: string): PromptResponse[] =>
    (promptsData ?? []).filter((p) => p.prompt_type === type);

  // Compared against what the partition was loaded with, so an untouched
  // mapping is omitted from the PATCH entirely.
  const generationPromptsChanged =
    JSON.stringify(generationPrompts) !== JSON.stringify(initialGenerationPrompts);

  const setGenerationPrompt = (type: string, name: string) => {
    setGenerationPrompts((prev) => {
      const next = { ...prev };
      if (name) next[type] = name;
      else delete next[type];
      return next;
    });
  };

  const validateLlm = useCallback(
    async (name: string) => {
      const ep = llmEndpoints?.find((e) => e.name === name);
      if (!ep) return;
      setLlmValidating(true);
      try {
        const res = await validateStoredModelEndpoint("llm", name);
        setLlmValidated(res.reachable);
        if (!res.reachable) {
          toast.error(res.detail || "LLM endpoint is unreachable");
        }
      } catch {
        setLlmValidated(false);
        toast.error("Failed to validate LLM endpoint");
      } finally {
        setLlmValidating(false);
      }
    },
    [llmEndpoints],
  );

  const handleChatLlmChange = (value: string) => {
    setChatLlm(value);
    if (value === "__default__") {
      setLlmValidated(true);
    } else {
      setLlmValidated(null);
      validateLlm(value);
    }
  };

  // Validate the initially-set LLM once endpoints are loaded
  useEffect(() => {
    if (partition.chat_llm && llmEndpoints && llmValidated === null && !llmValidating) {
      validateLlm(partition.chat_llm);
    }
  }, [partition.chat_llm, llmEndpoints, llmValidated, llmValidating, validateLlm]);

  const indexationPresets = presetsData?.filter((p) => p.preset_type === "indexation") ?? [];
  const retrievalPresets = presetsData?.filter((p) => p.preset_type === "retrieval") ?? [];

  const mutation = useMutation({
    mutationFn: () =>
      updatePartition(partition.name, {
        description: description || undefined,
        chat_history_depth: intOr(chatHistoryDepth, 0),
        indexation_preset: indexationPreset,
        retrieval_preset: retrievalPreset,
        chat_llm: chatLlm === "__default__" ? null : chatLlm,
        // Only sent when this editor actually changed it. The backend validates
        // every name in the mapping, so resubmitting an untouched-but-stale
        // reference (its prompt since renamed or deleted) would 422 the whole
        // PATCH and block unrelated edits like the description — and a non-admin
        // owner, for whom this picker is disabled, could never clear it.
        ...(generationPromptsChanged ? { generation_prompt_names: generationPrompts } : {}),
      }),
    onSuccess: () => {
      toast.success("Partition updated");
      queryClient.invalidateQueries({
        queryKey: ["partition", partition.name],
      });
    },
    onError: (error: Error) => {
      toast.error(`Failed to update: ${error.message}`);
    },
  });

  const handleSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    if (partitionsQuery.isLoadingError || optionLoading || optionInitialLoadFailed) return;
    if (!indexationPreset.trim() || !retrievalPreset.trim()) {
      toast.error("Presets are required");
      return;
    }
    if (intOr(chatHistoryDepth, 0) < 1) {
      toast.error("Chat history depth must be at least 1");
      return;
    }
    mutation.mutate();
  };

  if (partitionsQuery.isLoading) {
    return (
      <Card>
        <CardHeader>
          <CardTitle className="text-base">General Settings</CardTitle>
        </CardHeader>
        <CardContent>
          <p className="text-sm text-muted-foreground" role="status">
            Checking your partition permissions…
          </p>
        </CardContent>
      </Card>
    );
  }

  if (partitionsQuery.isLoadingError) {
    return (
      <QueryErrorNotice
        title="Partition permissions could not be checked"
        message="We can't confirm whether you can edit these settings. Retry before making changes."
        isRetrying={partitionsQuery.isFetching}
        onRetry={() => void partitionsQuery.refetch()}
      />
    );
  }

  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-base">General Settings</CardTitle>
      </CardHeader>
      <CardContent>
        {partitionsQuery.isRefetchError && (
          <div className="mb-4">
            <QueryErrorNotice
              title="Partition permissions could not be refreshed"
              message="Using the last known permission. It may be out of date."
              isRetrying={partitionsQuery.isFetching}
              onRetry={() => void partitionsQuery.refetch()}
              stale
            />
          </div>
        )}
        {isAdmin && optionLoading && (
          <p className="mb-4 text-sm text-muted-foreground" role="status">
            Loading preset, model, and prompt options…
          </p>
        )}
        {optionReadFailed && (
          <div className="mb-4">
            <QueryErrorNotice
              title={optionInitialLoadFailed ? "Settings options could not be loaded" : "Settings options could not be refreshed"}
              message={optionInitialLoadFailed
                ? "Some preset, model, or prompt choices are unavailable. Retry before saving."
                : "Showing previously loaded choices. They may be out of date."}
              isRetrying={optionQueries.some((query) => query.isFetching)}
              onRetry={retryOptionReads}
              stale={!optionInitialLoadFailed}
            />
          </div>
        )}
        <form onSubmit={handleSubmit} className="space-y-6 max-w-5xl">
          {!canEdit && (
            <p className="rounded-md border bg-muted/50 px-3 py-2 text-sm text-muted-foreground">
              You have read-only access to this partition's settings. Only an owner can change them.
            </p>
          )}
          {canEdit && !isAdmin && (
            <p className="rounded-md border bg-muted/50 px-3 py-2 text-sm text-muted-foreground">
              Preset and model selection is managed by an administrator and can't be changed here.
            </p>
          )}
          <div className="space-y-2">
            <Label>Description</Label>
            <Textarea
              placeholder="Partition description..."
              className="min-h-[80px]"
              value={description}
              onChange={(e) => setDescription(e.target.value)}
              disabled={!canEdit}
            />
          </div>
          <div className="grid grid-cols-2 lg:grid-cols-4 gap-6">
            <div className="space-y-2">
              <Label className="text-muted-foreground">Dimension</Label>
              <p className="text-sm font-medium pt-1">
                {partition.dimension ?? (
                  <span className="text-muted-foreground font-normal">Not indexed yet</span>
                )}
              </p>
            </div>
            <div className="space-y-2">
              <Label className="text-muted-foreground">Embedder</Label>
              <div className="flex flex-wrap items-center gap-x-2 gap-y-1 pt-1">
                <p className="text-sm font-medium">{currentEmbedderName}</p>
                {canSwapEmbedder && (
                  <TooltipProvider>
                    <Tooltip>
                      <TooltipTrigger asChild>
                        <Button
                          type="button"
                          variant="outline"
                          size="sm"
                          className="h-6 gap-1 px-2 text-xs font-normal text-muted-foreground hover:text-foreground"
                          onClick={() => setSwapTarget("")}
                        >
                          <ArrowLeftRight className="h-3 w-3" />
                          Change
                        </Button>
                      </TooltipTrigger>
                      <TooltipContent className="max-w-xs">
                        Move this partition to another embedder. Its files are re-embedded first;
                        searches keep using {currentEmbedderName} until that finishes.
                      </TooltipContent>
                    </Tooltip>
                  </TooltipProvider>
                )}
                {canSwapEmbedder && <NewBadge feature="partitions.embedder_swap" />}
              </div>
            </div>
            <div className="space-y-2">
              <Label className="text-muted-foreground">Documents</Label>
              <p className="text-sm font-medium pt-1">{partition.document_count}</p>
            </div>
          </div>
          <EmbedderSwapBanner swap={embedderSwap} canCancel={canEdit} endpoints={embedderEndpoints} />
          <EmbedderProvenance drift={embedderDrift} onReembed={reembedDrifted} />
          {/* A running swap is already the fix: no need to interrupt about the drift it repairs. */}
          {!swapRunning && (
            <EmbedderDriftDialog partition={partition.name} drift={embedderDrift} onReembed={reembedDrifted} />
          )}
          {swapTarget !== null && (
            <ChangeEmbedderDialog
              partition={partition.name}
              currentEmbedder={partition.embedder}
              documentCount={partition.document_count}
              endpoints={embedderEndpoints ?? []}
              initialTarget={swapTarget}
              onClose={() => setSwapTarget(null)}
            />
          )}
          <div className="pt-2 grid grid-cols-2 lg:grid-cols-4 gap-6">
            <div className="space-y-2">
              <Label>Indexation Preset</Label>
              <Select value={indexationPreset} onValueChange={setIndexationPreset} disabled={!canEdit || !isAdmin}>
                <SelectTrigger className="w-full">
                  <SelectValue placeholder="Select preset" />
                </SelectTrigger>
                <SelectContent>
                  {indexationPresets.map((p) => (
                    <SelectItem key={p.name} value={p.name}>
                      {p.name}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
            <div className="space-y-2">
              <Label>Retrieval Preset</Label>
              <Select value={retrievalPreset} onValueChange={setRetrievalPreset} disabled={!canEdit || !isAdmin}>
                <SelectTrigger className="w-full">
                  <SelectValue placeholder="Select preset" />
                </SelectTrigger>
                <SelectContent>
                  {retrievalPresets.map((p) => (
                    <SelectItem key={p.name} value={p.name}>
                      {p.name}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
            <div className="space-y-2">
              <Label className="flex items-center gap-1.5">
                Chat LLM
                {llmValidating && <Loader2 className="h-3.5 w-3.5 animate-spin text-muted-foreground" />}
                {!llmValidating && llmValidated === true && chatLlm !== "__default__" && (
                  <CheckCircle className="h-3.5 w-3.5 text-green-500" />
                )}
                {!llmValidating && llmValidated === false && (
                  <XCircle className="h-3.5 w-3.5 text-destructive" />
                )}
              </Label>
              <Select value={chatLlm} onValueChange={handleChatLlmChange} disabled={!canEdit || !isAdmin}>
                <SelectTrigger className="w-full">
                  <SelectValue placeholder="Select LLM" />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="__default__">Default (from retrieval config)</SelectItem>
                  {llmEndpoints?.map((ep) => (
                    <SelectItem key={ep.name} value={ep.name}>
                      {ep.name}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
            {GENERATION_PROMPT_TYPES.map((t) => {
              const options = promptsByType(t.value);
              return (
                <div key={t.value} className="space-y-2">
                  <Label>{t.label}</Label>
                  <Select
                    value={promptSelectValue(generationPrompts[t.value])}
                    onValueChange={(v) => setGenerationPrompt(t.value, promptOptionToName(v))}
                    disabled={!canEdit || !isAdmin}
                  >
                    <SelectTrigger className="w-full">
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      <SelectItem value={PROMPT_DEFAULT_OPTION}>Use default</SelectItem>
                      {options.map((p) => (
                        <SelectItem key={p.id} value={promptOptionValue(p.name)}>
                          {p.name}{p.is_default ? " (default)" : ""}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                </div>
              );
            })}
          </div>
          <div className="space-y-2">
            <Label className="flex items-center gap-1.5">
              Chat History Depth *
              <TooltipProvider>
                <Tooltip>
                  <TooltipTrigger type="button" className="cursor-help">
                    <Info className="h-3.5 w-3.5 text-muted-foreground" />
                  </TooltipTrigger>
                  <TooltipContent className="max-w-xs">
                    Number of previous chat messages (including the current question) kept as context
                    for follow-up questions in this partition. Low values (e.g. 1) mean the assistant
                    won&apos;t see earlier turns in the conversation. Default: 4.
                  </TooltipContent>
                </Tooltip>
              </TooltipProvider>
            </Label>
            <Input
              type="number"
              min={1}
              required
              className="max-w-[8rem]"
              value={chatHistoryDepth}
              onChange={(e) => setChatHistoryDepth(e.target.value)}
              disabled={!canEdit}
            />
          </div>
          {canEdit && (
            <Button
              type="submit"
              disabled={
                mutation.isPending ||
                llmValidating ||
                llmValidated === false ||
                intOr(chatHistoryDepth, 0) < 1 ||
                optionLoading ||
                optionInitialLoadFailed
              }
            >
              <Save className="h-4 w-4" />
              {mutation.isPending ? "Saving..." : "Save Changes"}
            </Button>
          )}
        </form>
      </CardContent>
    </Card>
  );
}

// --- Pipeline Config Tab ---

function PipelineConfigTab({ partition }: { partition: PartitionConfig }) {
  const renderConfigValue = (value: unknown): string => {
    if (value === null || value === undefined) return "—";
    if (typeof value === "boolean") return value ? "Yes" : "No";
    if (typeof value === "object") return JSON.stringify(value, null, 0);
    return String(value);
  };

  const renderConfigSection = (
    title: string,
    presetName: string,
    pipeline: Record<string, unknown>,
  ) => (
    <Card>
      <CardHeader>
        <CardTitle className="text-base">{title}: {presetName}</CardTitle>
      </CardHeader>
      <CardContent>
        {Object.keys(pipeline).length === 0 ? (
          <p className="text-sm text-muted-foreground">No configuration data.</p>
        ) : (
          <dl className="space-y-2">
            {Object.entries(pipeline).map(([key, value]) => (
              <div key={key} className="flex flex-wrap justify-between gap-x-4 gap-y-1 text-sm">
                <dt className="text-muted-foreground font-mono text-xs min-w-0 [overflow-wrap:anywhere]">{key}</dt>
                <dd className="ml-auto font-medium text-right min-w-0 [overflow-wrap:anywhere]">
                  {renderConfigValue(value)}
                </dd>
              </div>
            ))}
          </dl>
        )}
      </CardContent>
    </Card>
  );

  return (
    <div className="space-y-6">
      <div className="grid gap-6 lg:grid-cols-2">
        {renderConfigSection(
          "Indexation Preset",
          partition.indexation_preset,
          partition.indexation_pipeline ?? {},
        )}
        {renderConfigSection(
          "Retrieval Preset",
          partition.retrieval_preset,
          partition.retrieval_pipeline ?? {},
        )}
      </div>
      <div>
        <Link
          to="/presets"
          className="text-sm text-primary hover:underline inline-flex items-center gap-1"
        >
          Manage Presets
        </Link>
      </div>
    </div>
  );
}

// --- Users Tab ---

function UsersTab({ partitionName }: { partitionName: string }) {
  const [dialogOpen, setDialogOpen] = useState(false);
  const [selectedCandidates, setSelectedCandidates] = useState<PartitionMemberCandidate[]>([]);
  const [addFailures, setAddFailures] = useState<MemberAddFailure[]>([]);
  const [role, setRole] = useState("viewer");
  const [candidateSearch, setCandidateSearch] = useState("");
  const [debouncedCandidateSearch, setDebouncedCandidateSearch] = useState("");
  const queryClient = useQueryClient();
  const { canManageMembers } = usePermissions();

  const usersQuery = useQuery({
    queryKey: ["partition", partitionName, "users"],
    queryFn: () => listPartitionMembers(partitionName),
  });
  const usersAccessDenied = usersQuery.error instanceof ApiError && usersQuery.error.status === 403;

  // Only a partition owner or an admin (member or not) can manage members; the
  // caller's role comes from the membership-scoped partition list. Mirrors the
  // server's require_partition_member_manager check — others get a read-only view.
  const partitionsQuery = useQuery({ queryKey: ["partitions"], queryFn: listPartitions });
  const callerRole = partitionsQuery.data?.partitions.find((p) => p.partition === partitionName)?.role;
  const canManage = canManageMembers(callerRole);

  useEffect(() => {
    const timeout = window.setTimeout(() => {
      setDebouncedCandidateSearch(candidateSearch.trim());
    }, 250);
    return () => window.clearTimeout(timeout);
  }, [candidateSearch]);

  const normalizedCandidateSearch = candidateSearch.trim();
  const candidateSearchReady =
    /^\d+$/.test(normalizedCandidateSearch) || normalizedCandidateSearch.length >= 3;

  const candidatesQuery = useInfiniteQuery({
    queryKey: ["partition", partitionName, "member-candidates", debouncedCandidateSearch],
    queryFn: ({ pageParam }) =>
      listPartitionMemberCandidates(partitionName, {
        search: debouncedCandidateSearch,
        cursor: pageParam ?? undefined,
        limit: 25,
      }),
    initialPageParam: null as number | null,
    getNextPageParam: (lastPage) => lastPage.next_cursor ?? undefined,
    enabled:
      dialogOpen &&
      canManage &&
      (/^\d+$/.test(debouncedCandidateSearch) || debouncedCandidateSearch.length >= 3),
  });
  const candidates = candidatesQuery.data?.pages.flatMap((page) => page.candidates) ?? [];
  const candidateSearchPending =
    candidateSearchReady && normalizedCandidateSearch !== debouncedCandidateSearch;

  const addMutation = useMutation({
    mutationFn: async ({
      candidates: selected,
      selectedRole,
    }: {
      candidates: PartitionMemberCandidate[];
      selectedRole: PartitionRole;
    }) =>
      addPartitionMembers({
        partitionName,
        candidates: selected,
        role: selectedRole,
      }),
    onError: (error: Error) => {
      toast.error(`Failed to add users: ${error.message}`);
    },
    onSuccess: ({ addedCandidates, failures }) => {
      // The whole partition, not only its members: an admin who added themselves can now read it.
      queryClient.invalidateQueries({ queryKey: ["partition", partitionName] });
      queryClient.invalidateQueries({ queryKey: ["partitions"] });

      if (failures.length > 0) {
        setSelectedCandidates(failures.map((failure) => failure.candidate));
        setAddFailures(failures);
        const firstFailure = failures[0];
        toast.error(
          `${addedCandidates.length > 0 ? `${addedCandidates.length} added; ` : ""}${failures.length} failed: ${firstFailure.message}`,
        );
        return;
      }

      toast.success(
        `${addedCandidates.length} user${addedCandidates.length === 1 ? "" : "s"} added to partition`,
      );
      setDialogOpen(false);
      setSelectedCandidates([]);
      setAddFailures([]);
      setRole("viewer");
      setCandidateSearch("");
      setDebouncedCandidateSearch("");
    },
  });

  const removeMutation = useMutation({
    mutationFn: (uid: number) => removePartitionMember(partitionName, uid),
    onSuccess: () => {
      toast.success("User removed from partition");
      queryClient.invalidateQueries({
        queryKey: ["partition", partitionName, "users"],
      });
    },
    onError: (error: Error) => {
      toast.error(`Failed to remove user: ${error.message}`);
    },
  });

  const roleMutation = useMutation({
    mutationFn: ({ uid, newRole }: { uid: number; newRole: PartitionRole }) =>
      updatePartitionMemberRole(partitionName, uid, newRole),
    onSuccess: () => {
      toast.success("Role updated");
      queryClient.invalidateQueries({ queryKey: ["partition", partitionName, "users"] });
    },
    onError: (error: Error) => {
      toast.error(`Failed to update role: ${error.message}`);
    },
  });

  const handleAddUsers = () => {
    if (selectedCandidates.length === 0) {
      toast.error("Select at least one user");
      return;
    }
    setAddFailures([]);
    addMutation.mutate({
      candidates: selectedCandidates,
      selectedRole: role as PartitionRole,
    });
  };

  const handleDialogOpenChange = (open: boolean) => {
    if (!open && addMutation.isPending) return;
    setDialogOpen(open);
    if (!open) {
      setSelectedCandidates([]);
      setAddFailures([]);
      setRole("viewer");
      setCandidateSearch("");
      setDebouncedCandidateSearch("");
    }
  };

  return (
    <Card>
      <CardHeader className="flex flex-row items-center justify-between">
        <CardTitle className="text-base">Partition Users</CardTitle>
        {canManage && (
          <Button size="sm" onClick={() => setDialogOpen(true)}>
            <UserPlus className="h-4 w-4" />
            Add User
          </Button>
        )}
      </CardHeader>
      <CardContent>
        {usersQuery.isLoading ? (
          <div className="space-y-3">
            {Array.from({ length: 3 }).map((_, i) => (
              <Skeleton key={i} className="h-10 w-full" />
            ))}
          </div>
        ) : usersQuery.isLoadingError ? (
          <QueryErrorNotice
            title={usersQuery.error instanceof ApiError && usersQuery.error.status === 403
              ? "Partition users are not available to your role"
              : "Partition users could not be loaded"}
            message={usersAccessDenied
              ? "Only partition owners can view its members. Ask an owner to check this list."
              : "The member list is unavailable. Try again to reload it."}
            isRetrying={usersQuery.isFetching}
            onRetry={usersAccessDenied ? undefined : () => void usersQuery.refetch()}
            variant={usersAccessDenied ? "default" : undefined}
          />
        ) : (
          <>
            {usersQuery.isRefetchError && (
              <div className="mb-3">
                <QueryErrorNotice
                  title={usersAccessDenied
                    ? "Partition users are no longer available to your role"
                    : "Partition users could not be refreshed"}
                  message={usersAccessDenied
                    ? "Only partition owners can view its members. Ask an owner to check this list."
                    : "Showing the previously loaded members. They may be out of date."}
                  isRetrying={usersQuery.isFetching}
                  onRetry={usersAccessDenied ? undefined : () => void usersQuery.refetch()}
                  variant={usersAccessDenied ? "default" : undefined}
                  stale
                />
              </div>
            )}
            {usersQuery.data && usersQuery.data.members.length > 0 ? (
              <div className="overflow-x-auto rounded-md border">
                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead>User</TableHead>
                      <TableHead>Email</TableHead>
                      <TableHead>Role</TableHead>
                      <TableHead>Added</TableHead>
                      {canManage && <TableHead>Actions</TableHead>}
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {usersQuery.data.members.map((user) => (
                      <TableRow key={user.user_id}>
                        <TableCell className="text-sm">
                          <PartitionMemberIdentity member={user} />
                        </TableCell>
                        <TableCell className="text-sm">
                          <PartitionMemberEmail member={user} />
                        </TableCell>
                        <TableCell>
                          {canManage ? (
                            <Select
                              value={String(user.role)}
                              onValueChange={(v) => {
                                if (v !== user.role)
                                  roleMutation.mutate({ uid: user.user_id, newRole: v as PartitionRole });
                              }}
                            >
                              <SelectTrigger className="h-8 w-32 capitalize" disabled={roleMutation.isPending}>
                                <SelectValue />
                              </SelectTrigger>
                              <SelectContent>
                                <SelectItem value="viewer">Viewer</SelectItem>
                                <SelectItem value="editor">Editor</SelectItem>
                                <SelectItem value="owner">Owner</SelectItem>
                              </SelectContent>
                            </Select>
                          ) : (
                            <span className="capitalize">{user.role}</span>
                          )}
                        </TableCell>
                        <TableCell className="text-muted-foreground">
                          {formatDate(user.added_at)}
                        </TableCell>
                        {canManage && (
                          <TableCell>
                            <ConfirmDialog
                              title="Remove User"
                              description={`Remove ${describePartitionMember(user)} from this partition? They will lose access to partition data.`}
                              onConfirm={() => removeMutation.mutate(user.user_id)}
                            >
                              <Button
                                variant="ghost"
                                size="sm"
                                disabled={removeMutation.isPending}
                                aria-label={`Remove ${describePartitionMember(user)} from partition`}
                              >
                                <Trash2 className="h-3 w-3 text-destructive" />
                              </Button>
                            </ConfirmDialog>
                          </TableCell>
                        )}
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </div>
            ) : (
              <p className="text-sm text-muted-foreground text-center py-6">
                No users assigned to this partition yet.
              </p>
            )}
          </>
        )}

        <Dialog open={dialogOpen} onOpenChange={handleDialogOpenChange}>
          <DialogContent>
            <DialogHeader>
              <DialogTitle>Add Users to Partition</DialogTitle>
              <DialogDescription>
                Select users and assign the same partition role to each of them.
              </DialogDescription>
            </DialogHeader>
            <div className="space-y-4">
              <MemberPicker
                candidates={candidates}
                isLoading={candidatesQuery.isLoading || candidateSearchPending}
                isInitialError={candidatesQuery.isError && candidatesQuery.data === undefined}
                isRefreshError={
                  candidatesQuery.isRefetchError &&
                  candidatesQuery.data !== undefined &&
                  !candidatesQuery.isFetchNextPageError
                }
                isLoadMoreError={candidatesQuery.isFetchNextPageError}
                search={candidateSearch}
                searchReady={candidateSearchReady}
                onSearchChange={(search) => {
                  setCandidateSearch(search);
                  setAddFailures([]);
                }}
                onRetry={() => {
                  void candidatesQuery.refetch();
                }}
                hasMore={Boolean(candidatesQuery.hasNextPage)}
                isLoadingMore={candidatesQuery.isFetchingNextPage}
                onLoadMore={() => {
                  void candidatesQuery.fetchNextPage();
                }}
                selectedCandidates={selectedCandidates}
                onSelectionChange={(selection) => {
                  setSelectedCandidates(selection);
                  setAddFailures([]);
                }}
              />
              {addFailures.length > 0 && (
                <Alert variant="destructive">
                  <AlertTitle>Some users were not added</AlertTitle>
                  <AlertDescription>
                    <ul className="list-disc space-y-1 pl-4">
                      {addFailures.map((failure) => (
                        <li key={failure.candidate.user_id}>
                          {candidateLabel(failure.candidate)} ({candidateSecondaryLabel(failure.candidate)}):
                          {" "}
                          {failure.message}
                        </li>
                      ))}
                    </ul>
                  </AlertDescription>
                </Alert>
              )}
              <div className="space-y-2">
                <Label>Role</Label>
                <Select
                  value={role}
                  onValueChange={(value) => {
                    setRole(value);
                    setAddFailures([]);
                  }}
                >
                  <SelectTrigger className="w-full">
                    <SelectValue placeholder="Select a role" />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="viewer">Viewer — read &amp; chat only</SelectItem>
                    <SelectItem value="editor">Editor — add, edit &amp; delete documents</SelectItem>
                    <SelectItem value="owner">Owner — full control (members &amp; deletion)</SelectItem>
                  </SelectContent>
                </Select>
              </div>
            </div>
            <DialogFooter>
              <Button
                type="button"
                variant="outline"
                onClick={() => handleDialogOpenChange(false)}
                disabled={addMutation.isPending}
              >
                Cancel
              </Button>
              <Button
                onClick={handleAddUsers}
                disabled={addMutation.isPending || selectedCandidates.length === 0}
              >
                {addMutation.isPending
                  ? "Adding..."
                  : selectedCandidates.length === 0
                    ? "Add Users"
                    : `Add ${selectedCandidates.length} User${selectedCandidates.length === 1 ? "" : "s"}`}
              </Button>
            </DialogFooter>
          </DialogContent>
        </Dialog>
      </CardContent>
    </Card>
  );
}

// --- Main Detail Page ---

export default function PartitionDetailPage() {
  const { name } = useParams<{ name: string }>();

  const partitionQuery = useQuery({
    queryKey: ["partition", name],
    queryFn: () => getPartitionConfig(name!),
    enabled: !!name,
  });
  const partitionAccessDenied = partitionQuery.error instanceof ApiError && partitionQuery.error.status === 403;
  const { isAdmin } = usePermissions();

  if (!name) {
    return (
      <div className="text-center py-12 text-muted-foreground">
        Invalid partition name.
      </div>
    );
  }

  if (partitionQuery.isLoading) {
    return (
      <div>
        <div className="flex items-center gap-4 mb-6">
          <Skeleton className="h-9 w-9" />
          <div>
            <Skeleton className="h-7 w-48 mb-2" />
            <Skeleton className="h-4 w-64" />
          </div>
        </div>
        <Skeleton className="h-10 w-80 mb-6" />
        <div className="space-y-4">
          <Skeleton className="h-64 w-full" />
        </div>
      </div>
    );
  }

  if (partitionQuery.isLoadingError && partitionQuery.error instanceof ApiError && partitionQuery.error.status === 404) {
    return (
      <div className="text-center py-12">
        <p className="text-destructive mb-4">Partition not found.</p>
        <Button variant="outline" asChild>
          <Link to="/partitions">
            <ArrowLeft className="h-4 w-4" />
            Back to Partitions
          </Link>
        </Button>
      </div>
    );
  }

  // An admin who isn't a member can't read the partition but manages its members.
  if (partitionQuery.isLoadingError && partitionAccessDenied && isAdmin) {
    return (
      <div>
        <PageHeader
          title={name}
          description="Members only"
          actions={
            <Button variant="outline" asChild>
              <Link to="/partitions">
                <ArrowLeft className="h-4 w-4" />
                Back
              </Link>
            </Button>
          }
        />
        <p className="mb-6 rounded-md border bg-muted/50 p-3 text-sm" role="status">
          You aren't a member of this partition. As an admin you can manage its members; its documents and
          settings stay hidden unless you add yourself.
        </p>
        <UsersTab partitionName={name} />
      </div>
    );
  }

  if (partitionQuery.isLoadingError) {
    return (
      <div className="space-y-4">
        <QueryErrorNotice
          title={partitionAccessDenied ? "Partition is not available to your role" : "Partition could not be loaded"}
          message={partitionAccessDenied
            ? "You don't have access to this partition. Ask an owner to grant access."
            : "The partition details are unavailable. Try again to reload them."}
          isRetrying={partitionQuery.isFetching}
          onRetry={partitionAccessDenied ? undefined : () => void partitionQuery.refetch()}
          variant={partitionAccessDenied ? "default" : undefined}
        />
        <Button variant="outline" asChild>
          <Link to="/partitions"><ArrowLeft className="h-4 w-4" />Back to Partitions</Link>
        </Button>
      </div>
    );
  }

  if (!partitionQuery.data) return null;

  const partition = partitionQuery.data!;

  return (
    <div>
      <PageHeader
        title={partition.name}
        description={partition.description || "No description"}
        actions={
          <Button variant="outline" asChild>
            <Link to="/partitions">
              <ArrowLeft className="h-4 w-4" />
              Back
            </Link>
          </Button>
        }
      />

      {partitionQuery.isRefetchError && (
        <div className="mb-4">
          <QueryErrorNotice
            title={partitionAccessDenied
              ? "Partition is no longer available to your role"
              : "Partition could not be refreshed"}
            message={partitionAccessDenied
              ? "You don't have access to this partition. Ask an owner to grant access."
              : "Showing the previously loaded partition. It may be out of date."}
            isRetrying={partitionQuery.isFetching}
            onRetry={partitionAccessDenied ? undefined : () => void partitionQuery.refetch()}
            variant={partitionAccessDenied ? "default" : undefined}
            stale
          />
        </div>
      )}

      <Tabs defaultValue="general">
        <TabsList>
          <TabsTrigger value="general">General</TabsTrigger>
          <TabsTrigger value="pipeline">Pipeline Config</TabsTrigger>
          <TabsTrigger value="users">Users</TabsTrigger>
          <TabsTrigger value="workspaces">
            Workspaces <NewBadge feature="partitions.workspaces" />
          </TabsTrigger>
        </TabsList>

        <TabsContent value="general" className="mt-6">
          <GeneralTab partition={partition} />
        </TabsContent>

        <TabsContent value="pipeline" className="mt-6">
          <PipelineConfigTab partition={partition} />
        </TabsContent>

        <TabsContent value="users" className="mt-6">
          <UsersTab partitionName={partition.name} />
        </TabsContent>

        <TabsContent value="workspaces" className="mt-6">
          <WorkspacesTab key={partition.name} partition={partition.name} />
        </TabsContent>
      </Tabs>
    </div>
  );
}
