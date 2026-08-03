"use client";

import {
  AlertDialog,
  AlertDialogBody,
  AlertDialogContent,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogOverlay,
  Box,
  Button,
  ButtonGroup,
  Flex,
  HStack,
  Text,
  useColorModeValue,
  useToast,
} from "@chakra-ui/react";
import { useCallback, useEffect, useRef, useState } from "react";

import { JobTable } from "@/components/JobTable";
import {
  type BulkResult,
  type Job,
  bulkArchiveDeadLetters,
  bulkRetryDeadLetters,
  bulkUnarchiveDeadLetters,
  listJobs,
  purgeDeadLetters,
} from "@/lib/api";

interface Props {
  refreshKey: number;
  onChanged: () => void;
  onSelectJob: (job: Job) => void;
}

type View = "review" | "archived";

export function DeadLetterPanel({ refreshKey, onChanged, onSelectJob }: Props) {
  const toast = useToast();
  const purgeRef = useRef<HTMLButtonElement>(null);

  const [view, setView] = useState<View>("review");
  const [jobs, setJobs] = useState<Job[]>([]);
  const [loading, setLoading] = useState(true);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [busy, setBusy] = useState(false);
  const [confirmPurge, setConfirmPurge] = useState(false);

  const barBg = useColorModeValue("blue.50", "whiteAlpha.100");
  const mutedText = useColorModeValue("gray.500", "gray.400");

  const archived = view === "archived";

  const load = useCallback(async () => {
    try {
      const data = await listJobs({ status: "failed", archived, limit: 200 });
      setJobs(data.items);
      // Drop selections for rows that are no longer in this view, so a bulk
      // action can never act on something the user can't see.
      setSelected((prev) => {
        const visible = new Set(data.items.map((j) => j.id));
        return new Set([...prev].filter((id) => visible.has(id)));
      });
    } catch {
      /* the parent's poll surfaces auth/network errors */
    } finally {
      setLoading(false);
    }
  }, [archived]);

  useEffect(() => {
    void load();
  }, [load, refreshKey]);

  function toggle(id: string) {
    setSelected((prev) => {
      const next = new Set(prev);
      next.has(id) ? next.delete(id) : next.add(id);
      return next;
    });
  }

  function toggleAll() {
    setSelected((prev) =>
      prev.size === jobs.length ? new Set() : new Set(jobs.map((j) => j.id)),
    );
  }

  async function run(
    label: string,
    fn: () => Promise<BulkResult>,
    tone: "success" | "warning" = "success",
  ) {
    setBusy(true);
    try {
      const result = await fn();
      toast({
        title: `${label}: ${result.affected} job${result.affected === 1 ? "" : "s"}`,
        description: result.capped
          ? "Batch limit reached — run it again to continue."
          : undefined,
        status: result.affected === 0 ? "info" : tone,
        duration: 4000,
        isClosable: true,
      });
      setSelected(new Set());
      await load();
      onChanged();
    } catch (err) {
      toast({
        title: `${label} failed`,
        description: err instanceof Error ? err.message : undefined,
        status: "error",
        duration: 5000,
        isClosable: true,
      });
    } finally {
      setBusy(false);
      setConfirmPurge(false);
    }
  }

  // Empty selection means "everything matching the current filter" — that is
  // the whole point of bulk-by-filter, so the button labels say which it is.
  const ids = selected.size > 0 ? [...selected] : undefined;
  const scope = selected.size > 0 ? `${selected.size} selected` : "all shown";

  return (
    <Box>
      <Flex align="center" gap={3} wrap="wrap" mb={3}>
        <ButtonGroup size="sm" isAttached variant="outline">
          <Button
            onClick={() => setView("review")}
            isActive={view === "review"}
            _active={{ bg: barBg }}
          >
            Needs review
          </Button>
          <Button
            onClick={() => setView("archived")}
            isActive={view === "archived"}
            _active={{ bg: barBg }}
          >
            Archived
          </Button>
        </ButtonGroup>
        <Text fontSize="xs" color={mutedText}>
          {view === "review"
            ? "Permanently failed jobs nobody has triaged yet"
            : "Reviewed and set aside — still recoverable"}
        </Text>
      </Flex>

      {jobs.length > 0 && (
        <HStack
          spacing={2}
          p={2}
          mb={3}
          bg={barBg}
          borderRadius="md"
          wrap="wrap"
        >
          <Text fontSize="sm" fontWeight="medium" px={1}>
            Act on {scope}
          </Text>
          <Box flex={1} />
          <Button
            size="xs"
            colorScheme="blue"
            isLoading={busy}
            onClick={() =>
              run("Re-queued", () =>
                bulkRetryDeadLetters({ ids, archived: ids ? null : archived }),
              )
            }
          >
            Retry
          </Button>
          {view === "review" ? (
            <Button
              size="xs"
              isLoading={busy}
              onClick={() => run("Archived", () => bulkArchiveDeadLetters({ ids }))}
            >
              Archive
            </Button>
          ) : (
            <>
              <Button
                size="xs"
                isLoading={busy}
                onClick={() =>
                  run("Restored", () => bulkUnarchiveDeadLetters({ ids }))
                }
              >
                Unarchive
              </Button>
              <Button
                size="xs"
                colorScheme="red"
                variant="outline"
                isLoading={busy}
                onClick={() => setConfirmPurge(true)}
              >
                Purge
              </Button>
            </>
          )}
        </HStack>
      )}

      <JobTable
        jobs={jobs}
        loading={loading}
        busyId={null}
        onAction={() => undefined}
        onSelect={onSelectJob}
        selection={{ selected, onToggle: toggle, onToggleAll: toggleAll }}
        emptyMessage={
          view === "review"
            ? "Nothing to triage — no untouched failures."
            : "No archived dead letters."
        }
      />

      <AlertDialog
        isOpen={confirmPurge}
        leastDestructiveRef={purgeRef}
        onClose={() => setConfirmPurge(false)}
      >
        <AlertDialogOverlay>
          <AlertDialogContent>
            <AlertDialogHeader fontSize="lg">Purge dead letters?</AlertDialogHeader>
            <AlertDialogBody>
              This permanently deletes {scope} archived dead letter
              {selected.size === 1 ? "" : "s"} and their logs. It cannot be undone.
              Jobs that have not been archived are never touched.
            </AlertDialogBody>
            <AlertDialogFooter gap={2}>
              <Button ref={purgeRef} onClick={() => setConfirmPurge(false)}>
                Cancel
              </Button>
              <Button
                colorScheme="red"
                isLoading={busy}
                onClick={() =>
                  run("Purged", () => purgeDeadLetters({ ids }), "warning")
                }
              >
                Delete permanently
              </Button>
            </AlertDialogFooter>
          </AlertDialogContent>
        </AlertDialogOverlay>
      </AlertDialog>
    </Box>
  );
}
