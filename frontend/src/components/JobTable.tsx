"use client";

import {
  Badge,
  Box,
  Button,
  Checkbox,
  Code,
  Flex,
  HStack,
  Progress,
  Spinner,
  Table,
  TableContainer,
  Tbody,
  Td,
  Text,
  Th,
  Thead,
  Tooltip,
  Tr,
  useColorModeValue,
} from "@chakra-ui/react";

import { type Job, STATUS_COLORS } from "@/lib/api";

interface Props {
  jobs: Job[];
  loading: boolean;
  onAction: (action: "retry" | "cancel", job: Job) => void;
  onSelect: (job: Job) => void;
  busyId: string | null;
  /** Row selection is opt-in; only the dead-letter tab turns it on. */
  selection?: {
    selected: Set<string>;
    onToggle: (id: string) => void;
    onToggleAll: () => void;
  };
  emptyMessage?: string;
  /** Called when the scroll position nears the bottom, to append the next page. */
  onReachEnd?: () => void;
  loadingMore?: boolean;
  /** Total matching rows, so the footer can say what is left. */
  total?: number;
}

/** How close to the bottom (px) counts as "nearly there". */
const LOAD_MORE_THRESHOLD = 120;

function relativeTime(iso: string): string {
  const seconds = Math.round((Date.now() - new Date(iso).getTime()) / 1000);
  if (seconds < 60) return `${seconds}s ago`;
  if (seconds < 3600) return `${Math.round(seconds / 60)}m ago`;
  if (seconds < 86_400) return `${Math.round(seconds / 3600)}h ago`;
  return `${Math.round(seconds / 86_400)}d ago`;
}

function untilTime(iso: string): string {
  const seconds = Math.round((new Date(iso).getTime() - Date.now()) / 1000);
  if (seconds <= 0) return "due now";
  if (seconds < 60) return `in ${seconds}s`;
  if (seconds < 3600) return `in ${Math.round(seconds / 60)}m`;
  if (seconds < 86_400) return `in ${Math.round(seconds / 3600)}h`;
  return `in ${Math.round(seconds / 86_400)}d`;
}

function summarize(job: Job): string {
  // A scheduled job has no result yet; when it runs is the useful fact.
  if (job.status === "scheduled" && job.scheduled_at) {
    return `runs ${untilTime(job.scheduled_at)} · ${new Date(
      job.scheduled_at,
    ).toLocaleString()}`;
  }
  if (job.status === "failed" || job.error) {
    const message = job.error?.message;
    return typeof message === "string" ? message : "—";
  }
  if (job.status === "completed" && job.result) {
    const result = job.result as Record<string, unknown>;
    const highlight =
      result.message_id ?? result.file_url ?? result.status_code ?? result.total;
    return highlight !== undefined ? String(highlight) : "done";
  }
  return "—";
}

export function JobTable({
  jobs,
  loading,
  onAction,
  onSelect,
  busyId,
  selection,
  emptyMessage,
  onReachEnd,
  loadingMore = false,
  total,
}: Props) {
  // The sticky header must be opaque in both themes, or scrolled rows show through.
  const headerBg = useColorModeValue("white", "gray.700");
  const mutedText = useColorModeValue("gray.500", "gray.400");
  const faintText = useColorModeValue("gray.400", "gray.500");
  const bodyText = useColorModeValue("gray.600", "gray.300");
  const hoverBg = useColorModeValue("gray.50", "whiteAlpha.100");

  if (!loading && jobs.length === 0) {
    return (
      <Box py={12} textAlign="center" color={mutedText}>
        <Text>{emptyMessage ?? "No jobs yet."}</Text>
        {!emptyMessage && (
          <Text fontSize="sm">Submit one to see it move through the queue.</Text>
        )}
      </Box>
    );
  }

  const hasMore = total !== undefined && jobs.length < total;

  function onScroll(event: React.UIEvent<HTMLDivElement>) {
    if (!onReachEnd || !hasMore || loadingMore) return;
    const el = event.currentTarget;
    if (el.scrollHeight - el.scrollTop - el.clientHeight < LOAD_MORE_THRESHOLD) {
      onReachEnd();
    }
  }

  return (
    <>
    <TableContainer overflowY="auto" maxH="480px" onScroll={onScroll}>
      <Table size="sm" variant="simple">
        <Thead position="sticky" top={0} bg={headerBg} zIndex={1}>
          <Tr>
            {selection && (
              <Th w="1%">
                <Checkbox
                  isChecked={jobs.length > 0 && selection.selected.size === jobs.length}
                  isIndeterminate={
                    selection.selected.size > 0 &&
                    selection.selected.size < jobs.length
                  }
                  onChange={selection.onToggleAll}
                  aria-label="Select all rows"
                />
              </Th>
            )}
            <Th>Type</Th>
            <Th>Status</Th>
            <Th isNumeric>Priority</Th>
            <Th isNumeric>Attempts</Th>
            <Th>Progress</Th>
            <Th>Result / error</Th>
            <Th>Created</Th>
            <Th>Actions</Th>
          </Tr>
        </Thead>
        <Tbody>
          {jobs.map((job) => {
            // Enablement mirrors the API's own rules; the API still enforces them
            // and returns 409 if this row was stale when clicked.
            const canRetry = job.status === "failed";
            const canCancel =
              job.status === "pending" || job.status === "scheduled";

            return (
              <Tr
                key={job.id}
                onClick={() => onSelect(job)}
                cursor="pointer"
                _hover={{ bg: hoverBg }}
              >
                {selection && (
                  <Td onClick={(event) => event.stopPropagation()}>
                    <Checkbox
                      isChecked={selection.selected.has(job.id)}
                      onChange={() => selection.onToggle(job.id)}
                      aria-label={`Select ${job.type} job`}
                    />
                  </Td>
                )}
                <Td>
                  <Code fontSize="xs">{job.type}</Code>
                  {job.archived_at && (
                    <Badge ml={2} fontSize="0.6rem" variant="outline">
                      archived
                    </Badge>
                  )}
                </Td>
                <Td>
                  <Badge colorScheme={STATUS_COLORS[job.status]}>
                    {job.status}
                  </Badge>
                </Td>
                <Td isNumeric>{job.priority}</Td>
                <Td isNumeric>
                  {job.attempts}/{job.max_attempts}
                </Td>
                <Td w="120px">
                  {job.status === "processing" ? (
                    <Progress
                      value={job.progress}
                      size="xs"
                      colorScheme="blue"
                      borderRadius="full"
                      hasStripe
                      isAnimated
                    />
                  ) : (
                    <Text fontSize="xs" color={faintText}>
                      {job.progress}%
                    </Text>
                  )}
                </Td>
                <Td maxW="240px" isTruncated title={summarize(job)}>
                  <Text fontSize="xs" color={bodyText}>
                    {summarize(job)}
                  </Text>
                </Td>
                <Td whiteSpace="nowrap" fontSize="xs" color={mutedText}>
                  {relativeTime(job.created_at)}
                </Td>
                {/* Stop row clicks (which open the drawer) from firing on buttons. */}
                <Td onClick={(event) => event.stopPropagation()}>
                  <HStack spacing={1}>
                    <Tooltip
                      label="Only failed jobs can be retried"
                      isDisabled={canRetry}
                    >
                      <Box>
                        <Button
                          size="xs"
                          isDisabled={!canRetry}
                          isLoading={busyId === job.id}
                          onClick={() => onAction("retry", job)}
                        >
                          Retry
                        </Button>
                      </Box>
                    </Tooltip>
                    <Tooltip
                      label="Only pending or scheduled jobs can be cancelled"
                      isDisabled={canCancel}
                    >
                      <Box>
                        <Button
                          size="xs"
                          isDisabled={!canCancel}
                          isLoading={busyId === job.id}
                          onClick={() => onAction("cancel", job)}
                        >
                          Cancel
                        </Button>
                      </Box>
                    </Tooltip>
                  </HStack>
                </Td>
              </Tr>
            );
          })}
        </Tbody>
      </Table>
    </TableContainer>

    {/* Footer sits outside the scroll area so it stays visible, and so the
        container's own height is not what pushes it out of view. */}
    {total !== undefined && jobs.length > 0 && (
      <Flex align="center" justify="center" gap={2} pt={3} fontSize="xs" color={mutedText}>
        {loadingMore ? (
          <>
            <Spinner size="xs" />
            <Text>Loading more…</Text>
          </>
        ) : hasMore ? (
          <>
            <Text>
              {jobs.length} of {total} — scroll for more
            </Text>
            <Button size="xs" variant="link" onClick={onReachEnd}>
              Load next
            </Button>
          </>
        ) : (
          <Text>All {total} loaded</Text>
        )}
      </Flex>
    )}
    </>
  );
}
