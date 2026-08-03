"use client";

import {
  Badge,
  Box,
  Code,
  Drawer,
  DrawerBody,
  DrawerCloseButton,
  DrawerContent,
  DrawerHeader,
  DrawerOverlay,
  HStack,
  Heading,
  Spinner,
  Stack,
  Text,
  useColorModeValue,
} from "@chakra-ui/react";
import { useEffect, useState } from "react";

import {
  type Job,
  type JobLog,
  STATUS_COLORS,
  getJobLogs,
} from "@/lib/api";

const LEVEL_COLORS: Record<JobLog["level"], string> = {
  info: "gray",
  warning: "orange",
  error: "red",
};

interface Props {
  job: Job | null;
  onClose: () => void;
}

export function JobDetailDrawer({ job, onClose }: Props) {
  const [logs, setLogs] = useState<JobLog[]>([]);
  const [loading, setLoading] = useState(false);

  const panelBg = useColorModeValue("gray.50", "gray.900");
  const mutedText = useColorModeValue("gray.500", "gray.400");

  useEffect(() => {
    if (!job) return;
    setLoading(true);
    getJobLogs(job.id)
      .then((data) => setLogs(data.items))
      .catch(() => setLogs([]))
      .finally(() => setLoading(false));
  }, [job]);

  const retryable = job?.error?.retryable;

  return (
    <Drawer isOpen={job !== null} onClose={onClose} size="md" placement="right">
      <DrawerOverlay />
      <DrawerContent>
        <DrawerCloseButton />
        <DrawerHeader>
          <HStack spacing={2}>
            <Code fontSize="sm">{job?.type}</Code>
            {job && (
              <Badge colorScheme={STATUS_COLORS[job.status]}>{job.status}</Badge>
            )}
          </HStack>
        </DrawerHeader>

        <DrawerBody>
          {job && (
            <Stack spacing={5} pb={8}>
              <Box>
                <Heading size="xs" mb={1}>
                  Attempts
                </Heading>
                <Text fontSize="sm">
                  {job.attempts} of {job.max_attempts}
                  {retryable === false && (
                    <Badge ml={2} colorScheme="red" variant="subtle">
                      not retryable
                    </Badge>
                  )}
                </Text>
                {retryable === false && (
                  <Text fontSize="xs" color={mutedText} mt={1}>
                    This failure cannot be fixed by retrying, so the remaining
                    attempts were skipped.
                  </Text>
                )}
              </Box>

              {job.error && (
                <Box>
                  <Heading size="xs" mb={1}>
                    Error
                  </Heading>
                  <Box bg={panelBg} p={3} borderRadius="md">
                    <Text fontSize="sm" fontWeight="medium">
                      {String(job.error.type ?? "Error")}
                    </Text>
                    <Text fontSize="sm">{String(job.error.message ?? "")}</Text>
                    {typeof job.error.traceback === "string" && (
                      <Code
                        display="block"
                        whiteSpace="pre-wrap"
                        fontSize="xs"
                        mt={2}
                        bg="transparent"
                        p={0}
                      >
                        {job.error.traceback}
                      </Code>
                    )}
                  </Box>
                </Box>
              )}

              {job.result && (
                <Box>
                  <Heading size="xs" mb={1}>
                    Result
                  </Heading>
                  <Code
                    display="block"
                    whiteSpace="pre-wrap"
                    fontSize="xs"
                    p={3}
                    borderRadius="md"
                  >
                    {JSON.stringify(job.result, null, 2)}
                  </Code>
                </Box>
              )}

              <Box>
                <Heading size="xs" mb={2}>
                  Log {loading && <Spinner size="xs" ml={2} />}
                </Heading>
                {!loading && logs.length === 0 && (
                  <Text fontSize="sm" color={mutedText}>
                    No log entries.
                  </Text>
                )}
                <Stack spacing={2}>
                  {logs.map((log) => (
                    <HStack key={log.id} align="flex-start" spacing={2}>
                      <Badge
                        colorScheme={LEVEL_COLORS[log.level]}
                        variant="subtle"
                        fontSize="0.6rem"
                      >
                        {log.level}
                      </Badge>
                      <Box flex={1}>
                        <Text fontSize="xs">{log.message}</Text>
                        <Text fontSize="0.65rem" color={mutedText}>
                          {new Date(log.created_at).toLocaleTimeString()}
                          {typeof log.meta?.attempt === "number" &&
                            ` · attempt ${log.meta.attempt}`}
                        </Text>
                      </Box>
                    </HStack>
                  ))}
                </Stack>
              </Box>
            </Stack>
          )}
        </DrawerBody>
      </DrawerContent>
    </Drawer>
  );
}
