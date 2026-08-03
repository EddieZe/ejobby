"use client";

import {
  Alert,
  AlertIcon,
  Badge,
  Box,
  Button,
  Card,
  CardBody,
  CardHeader,
  Container,
  Flex,
  HStack,
  Heading,
  Select,
  SimpleGrid,
  Spinner,
  Stack,
  Tab,
  TabList,
  TabPanel,
  TabPanels,
  Tabs,
  Text,
  Tooltip,
  useColorModeValue,
  useDisclosure,
  useToast,
} from "@chakra-ui/react";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useRef, useState } from "react";

import { ColorModeToggle } from "@/components/ColorModeToggle";
import { CreateJobModal } from "@/components/CreateJobModal";
import { DeadLetterPanel } from "@/components/DeadLetterPanel";
import { JobDetailDrawer } from "@/components/JobDetailDrawer";
import { JobTable } from "@/components/JobTable";
import { StatCards } from "@/components/StatCards";
import { StatusDonut } from "@/components/StatusDonut";
import { TypeBarChart } from "@/components/TypeBarChart";
import {
  ApiError,
  type Job,
  JOB_TYPES,
  POLL_INTERVAL_MS,
  type Stats,
  cancelJob,
  clearToken,
  getStats,
  getToken,
  listJobs,
  retryJob,
} from "@/lib/api";

/** Rows per lazy-loaded page. */
const PAGE_SIZE = 50;
/** The API caps one page at 200, which bounds how much a poll can refresh. */
const API_MAX_PAGE = 200;

/** Keep the first occurrence of each id, preserving order. */
function dedupe(items: Job[]): Job[] {
  const seen = new Set<string>();
  return items.filter((job) => !seen.has(job.id) && seen.add(job.id));
}

const STATUSES = [
  "scheduled",
  "pending",
  "processing",
  "completed",
  "failed",
  "cancelled",
];

export default function DashboardPage() {
  const router = useRouter();
  const toast = useToast();
  const { isOpen, onOpen, onClose } = useDisclosure();

  const [jobs, setJobs] = useState<Job[]>([]);
  // Total matching the current filters, which is not the same as how many were
  // fetched — the list is capped, so the two need showing separately.
  const [jobTotal, setJobTotal] = useState(0);
  const [stats, setStats] = useState<Stats | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [statusFilter, setStatusFilter] = useState("");
  const [typeFilter, setTypeFilter] = useState("");
  const [selected, setSelected] = useState<Job | null>(null);
  const [busyId, setBusyId] = useState<string | null>(null);
  // Bumped on every successful poll so the dead-letter tab refetches in step
  // with the rest of the dashboard without owning a second timer.
  const [refreshKey, setRefreshKey] = useState(0);
  const [loadingMore, setLoadingMore] = useState(false);

  const deadLetterCount = stats?.dead_letters.unarchived ?? 0;
  const truncated = jobTotal > jobs.length;

  const pageBg = useColorModeValue("gray.50", "gray.900");
  const headerBg = useColorModeValue("white", "gray.800");
  const mutedText = useColorModeValue("gray.500", "gray.400");

  // Filters change often; keep the polling effect from restarting on every keystroke.
  const filters = useRef({ status: "", type: "" });
  filters.current = { status: statusFilter, type: typeFilter };

  // Mirrored into refs so `refresh` has no reactive dependency on them — reading
  // jobs.length directly would rebuild the callback every poll and restart the
  // interval on every tick.
  const loadedCount = useRef(0);
  const totalCount = useRef(0);
  const loadingMoreRef = useRef(false);
  // `${watermark}|${total}` from the last poll whose job list we actually took.
  const lastSignature = useRef<string | null>(null);
  loadedCount.current = jobs.length;
  totalCount.current = jobTotal;

  /**
   * Poll. Fetches stats every time (the cards and charts need them), but only
   * re-fetches the job list when the server says something actually changed.
   *
   * The job list is by far the heavier response — up to 200 rows each carrying
   * payload, result and error JSON — so skipping it when nothing moved avoids
   * both the transfer and a full table re-render on every tick.
   *
   * `force` bypasses the gate for a first load, a filter change, or straight
   * after the user acted, where waiting for the next poll would feel broken.
   */
  const refresh = useCallback(async (force = false) => {
    try {
      const nextStats = await getStats();
      setStats(nextStats);
      setError(null);

      // Capture from the same response that decided we should fetch; storing a
      // newer signature later could hide a change that landed in between.
      const signature = `${nextStats.watermark ?? ""}|${nextStats.total}`;
      if (!force && signature === lastSignature.current) {
        return; // nothing changed — the rendered list is still correct
      }

      // Refresh everything already on screen, not just the first page, so
      // lazy-loaded rows keep updating. Bounded by the API's page cap.
      const headCount = Math.min(
        Math.max(loadedCount.current, PAGE_SIZE),
        API_MAX_PAGE,
      );
      const data = await listJobs({
        status: filters.current.status || undefined,
        type: filters.current.type || undefined,
        limit: headCount,
      });
      // Replace the refreshed head, keep anything loaded beyond the cap. Dedupe
      // because a job created since the last poll shifts the offsets, which can
      // otherwise surface a row twice.
      setJobs((prev) =>
        dedupe([...data.items, ...prev.slice(data.items.length)]),
      );
      setJobTotal(data.total);
      lastSignature.current = signature;
      setRefreshKey((key) => key + 1);
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        // Expired token mid-poll: bounce to login rather than fail silently.
        clearToken();
        router.replace("/login");
        return;
      }
      setError(err instanceof Error ? err.message : "Failed to load jobs");
    } finally {
      setLoading(false);
    }
  }, [router]);

  useEffect(() => {
    if (!getToken()) {
      router.replace("/login");
      return;
    }

    let timer: ReturnType<typeof setInterval> | null = null;

    const start = () => {
      if (timer === null) timer = setInterval(() => refresh(), POLL_INTERVAL_MS);
    };
    const stop = () => {
      if (timer !== null) {
        clearInterval(timer);
        timer = null;
      }
    };

    // A hidden tab should not keep generating load; refetch immediately on return.
    const onVisibility = () => {
      if (document.hidden) {
        stop();
      } else {
        // Forced: whatever changed while hidden should be on screen at once.
        void refresh(true);
        start();
      }
    };

    void refresh(true);
    start();
    document.addEventListener("visibilitychange", onVisibility);

    return () => {
      stop();
      document.removeEventListener("visibilitychange", onVisibility);
    };
  }, [refresh, router]);

  /** Fetch the next page and append. Fired when the table nears its end. */
  const loadMore = useCallback(async () => {
    if (loadingMoreRef.current) return;
    if (loadedCount.current >= totalCount.current) return;

    loadingMoreRef.current = true;
    setLoadingMore(true);
    try {
      const data = await listJobs({
        status: filters.current.status || undefined,
        type: filters.current.type || undefined,
        limit: PAGE_SIZE,
        offset: loadedCount.current,
      });
      setJobs((prev) => dedupe([...prev, ...data.items]));
      setJobTotal(data.total);
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        clearToken();
        router.replace("/login");
      }
      // Anything else: the poll surfaces it; scrolling again retries.
    } finally {
      loadingMoreRef.current = false;
      setLoadingMore(false);
    }
  }, [router]);

  // A filter change makes the accumulated pages meaningless — start over at
  // page one rather than appending a different result set to the old one.
  useEffect(() => {
    setJobs([]);
    loadedCount.current = 0;
    lastSignature.current = null;
    void refresh(true);
  }, [statusFilter, typeFilter, refresh]);

  function onLogout() {
    clearToken();
    router.replace("/login");
  }

  async function onAction(action: "retry" | "cancel", job: Job) {
    setBusyId(job.id);
    try {
      await (action === "retry" ? retryJob(job.id) : cancelJob(job.id));
      toast({
        title: action === "retry" ? "Job re-queued" : "Job cancelled",
        status: "success",
        duration: 3000,
        isClosable: true,
      });
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        // The row was stale — the job changed status between poll and click.
        toast({
          title: "Job already moved on",
          description: err.message,
          status: "warning",
          duration: 5000,
          isClosable: true,
        });
      } else if (err instanceof ApiError && err.status === 401) {
        clearToken();
        router.replace("/login");
        return;
      } else {
        toast({
          title: `Could not ${action} the job`,
          description: err instanceof Error ? err.message : undefined,
          status: "error",
          duration: 5000,
          isClosable: true,
        });
      }
    } finally {
      setBusyId(null);
      // Refetch either way: on success to show the new status, on 409 to
      // replace the stale row that caused it. Forced: the user just acted.
      void refresh(true);
    }
  }

  return (
    <Box minH="100vh" bg={pageBg}>
      <Box bg={headerBg} borderBottomWidth="1px">
        <Container maxW="7xl" py={3}>
          <Flex align="center" gap={{ base: 2, md: 4 }}>
            <Heading size="sm">ejobby</Heading>
            {/* Drops out below md — the action buttons need the width more. */}
            <Badge
              colorScheme="blue"
              variant="subtle"
              display={{ base: "none", md: "inline-block" }}
            >
              Dashboard
            </Badge>
            <Box flex={1} />
            <Button size="sm" colorScheme="blue" onClick={onOpen} flexShrink={0}>
              Submit job
            </Button>
            <Button size="sm" variant="ghost" onClick={onLogout}>
              Sign out
            </Button>
            <ColorModeToggle />
          </Flex>
        </Container>
      </Box>

      <Container maxW="7xl" py={6}>
        <Stack spacing={4}>
          <StatCards stats={stats} />

          <SimpleGrid columns={{ base: 1, lg: 2 }} spacing={4}>
            <Card>
              <CardHeader pb={0}>
                <Heading size="sm">Jobs by status</Heading>
                <Text fontSize="xs" color={mutedText}>
                  Share of all jobs in each state
                </Text>
              </CardHeader>
              <CardBody>
                <StatusDonut stats={stats} />
              </CardBody>
            </Card>

            <Card>
              <CardHeader pb={0}>
                <Heading size="sm">Jobs by type</Heading>
                <Text fontSize="xs" color={mutedText}>
                  Total submitted per handler
                </Text>
              </CardHeader>
              <CardBody>
                <TypeBarChart stats={stats} />
              </CardBody>
            </Card>
          </SimpleGrid>

          <Card>
            <Tabs colorScheme="blue" isLazy>
              <CardHeader pb={0}>
                <Flex align="center" wrap="wrap" gap={3}>
                  <TabList borderBottom="none">
                    <Tab fontSize="sm">
                      All jobs
                      {stats !== null && (
                        <Tooltip
                          label={
                            truncated
                              ? `Showing the ${jobs.length} most recent of ${jobTotal} jobs matching the current filters`
                              : `${jobTotal} job${jobTotal === 1 ? "" : "s"} matching the current filters — all loaded`
                          }
                        >
                          <Badge
                            ml={2}
                            borderRadius="full"
                            colorScheme={truncated ? "orange" : "gray"}
                            variant="subtle"
                            sx={{ fontVariantNumeric: "tabular-nums" }}
                          >
                            {/* Only show a fraction when there is genuinely more
                                than is on screen; otherwise "183 / 183" is noise. */}
                            {truncated
                              ? `${jobs.length} / ${jobTotal}`
                              : jobTotal.toLocaleString()}
                          </Badge>
                        </Tooltip>
                      )}
                    </Tab>
                    <Tab fontSize="sm">
                      Dead letters
                      {deadLetterCount > 0 && (
                        <Badge ml={2} colorScheme="red" borderRadius="full">
                          {deadLetterCount}
                        </Badge>
                      )}
                    </Tab>
                  </TabList>
                  {loading && <Spinner size="sm" color="blue.400" />}
                  <Box flex={1} />
                  <Text fontSize="xs" color={mutedText}>
                    refreshing every {Math.round(POLL_INTERVAL_MS / 1000)}s
                  </Text>
                </Flex>
              </CardHeader>

              <CardBody pt={3}>
                {error && (
                  <Alert status="error" fontSize="sm" borderRadius="md" mb={3}>
                    <AlertIcon />
                    {error}
                  </Alert>
                )}

                <TabPanels>
                  <TabPanel p={0}>
                    <HStack spacing={2} mb={3} justify="flex-end">
                      <Select
                        size="sm"
                        w="160px"
                        value={statusFilter}
                        onChange={(e) => setStatusFilter(e.target.value)}
                      >
                        <option value="">All statuses</option>
                        {STATUSES.map((status) => (
                          <option key={status} value={status}>
                            {status}
                          </option>
                        ))}
                      </Select>
                      <Select
                        size="sm"
                        w="140px"
                        value={typeFilter}
                        onChange={(e) => setTypeFilter(e.target.value)}
                      >
                        <option value="">All types</option>
                        {JOB_TYPES.map((type) => (
                          <option key={type} value={type}>
                            {type}
                          </option>
                        ))}
                      </Select>
                    </HStack>
                    <JobTable
                      jobs={jobs}
                      loading={loading}
                      onAction={onAction}
                      onSelect={setSelected}
                      busyId={busyId}
                      onReachEnd={loadMore}
                      loadingMore={loadingMore}
                      total={jobTotal}
                    />
                  </TabPanel>

                  <TabPanel p={0}>
                    <DeadLetterPanel
                      refreshKey={refreshKey}
                      onChanged={() => refresh(true)}
                      onSelectJob={setSelected}
                    />
                  </TabPanel>
                </TabPanels>
              </CardBody>
            </Tabs>
          </Card>
        </Stack>
      </Container>

      <CreateJobModal isOpen={isOpen} onClose={onClose} onCreated={() => refresh(true)} />
      <JobDetailDrawer job={selected} onClose={() => setSelected(null)} />
    </Box>
  );
}
