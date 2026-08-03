"use client";

import {
  Alert,
  AlertIcon,
  Button,
  Code,
  Flex,
  FormControl,
  FormHelperText,
  FormLabel,
  Input,
  Modal,
  ModalBody,
  ModalCloseButton,
  ModalContent,
  ModalFooter,
  ModalHeader,
  ModalOverlay,
  NumberDecrementStepper,
  NumberIncrementStepper,
  NumberInput,
  NumberInputField,
  NumberInputStepper,
  Select,
  SimpleGrid,
  Stack,
  Switch,
  Textarea,
} from "@chakra-ui/react";
import { useState } from "react";

import {
  JOB_TYPES,
  type JobType,
  PAYLOAD_TEMPLATES,
  createJob,
} from "@/lib/api";

interface Props {
  isOpen: boolean;
  onClose: () => void;
  onCreated: () => void;
}

function minutesFromNow(minutes: number): Date {
  return new Date(Date.now() + minutes * 60_000);
}

/** Format for <input type="datetime-local">, which wants local wall-clock time. */
function localInputValue(date: Date): string {
  const offsetMs = date.getTimezoneOffset() * 60_000;
  return new Date(date.getTime() - offsetMs).toISOString().slice(0, 16);
}

function describeRunAt(value: string): string {
  const when = new Date(value);
  if (Number.isNaN(when.getTime())) return "";
  const minutes = Math.round((when.getTime() - Date.now()) / 60_000);
  if (minutes < 0) return "That time has already passed — the job will run immediately.";
  if (minutes < 60) return `Runs in about ${minutes} minute${minutes === 1 ? "" : "s"}.`;
  const hours = Math.round(minutes / 60);
  if (hours < 48) return `Runs in about ${hours} hour${hours === 1 ? "" : "s"}.`;
  return `Runs in about ${Math.round(hours / 24)} days.`;
}

export function CreateJobModal({ isOpen, onClose, onCreated }: Props) {
  const [type, setType] = useState<JobType>("email");
  const [payload, setPayload] = useState(PAYLOAD_TEMPLATES.email);
  const [priority, setPriority] = useState("0");
  const [maxAttempts, setMaxAttempts] = useState("3");
  const [idempotencyKey, setIdempotencyKey] = useState("");
  const [scheduleLater, setScheduleLater] = useState(false);
  const [runAt, setRunAt] = useState(() => localInputValue(minutesFromNow(5)));
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  // Switching type swaps in that type's template so nobody hand-writes JSON.
  function onTypeChange(next: JobType) {
    setType(next);
    setPayload(PAYLOAD_TEMPLATES[next]);
    setError(null);
  }

  function reset() {
    setType("email");
    setPayload(PAYLOAD_TEMPLATES.email);
    setPriority("0");
    setMaxAttempts("3");
    setIdempotencyKey("");
    setScheduleLater(false);
    setRunAt(localInputValue(minutesFromNow(5)));
    setError(null);
  }

  async function onSubmit() {
    let parsed: Record<string, unknown>;
    try {
      parsed = JSON.parse(payload);
    } catch {
      setError("Payload is not valid JSON");
      return;
    }

    let scheduledAt: string | null = null;
    if (scheduleLater) {
      const when = new Date(runAt);
      if (Number.isNaN(when.getTime())) {
        setError("Pick a valid date and time to run the job");
        return;
      }
      // The picker gives local wall-clock time with no offset. Converting here
      // means the API always receives an unambiguous instant, rather than having
      // to guess a timezone for a naive string.
      scheduledAt = when.toISOString();
    }

    setBusy(true);
    setError(null);
    try {
      await createJob({
        type,
        payload: parsed,
        priority: Number(priority) || 0,
        max_attempts: Number(maxAttempts) || 3,
        scheduled_at: scheduledAt,
        idempotency_key: idempotencyKey.trim() || null,
      });
      reset();
      onCreated();
      onClose();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to create job");
    } finally {
      setBusy(false);
    }
  }

  return (
    <Modal isOpen={isOpen} onClose={onClose} size="xl">
      <ModalOverlay />
      <ModalContent>
        <ModalHeader>Submit a job</ModalHeader>
        <ModalCloseButton />
        <ModalBody>
          <Stack spacing={4}>
            {error && (
              <Alert status="error" fontSize="sm" borderRadius="md">
                <AlertIcon />
                {error}
              </Alert>
            )}

            <FormControl>
              <FormLabel fontSize="sm">Type</FormLabel>
              <Select
                value={type}
                onChange={(e) => onTypeChange(e.target.value as JobType)}
              >
                {JOB_TYPES.map((jobType) => (
                  <option key={jobType} value={jobType}>
                    {jobType}
                  </option>
                ))}
              </Select>
              {type === "webhook" && (
                <FormHelperText>
                  Webhook jobs fail ~20% of the time on purpose — use them to watch
                  retries and backoff.
                </FormHelperText>
              )}
              {type === "batch" && (
                <FormHelperText>
                  Batch jobs report progress from 0 to 100 as items are processed.
                </FormHelperText>
              )}
            </FormControl>

            <FormControl>
              <FormLabel fontSize="sm">Payload</FormLabel>
              <Textarea
                value={payload}
                onChange={(e) => setPayload(e.target.value)}
                rows={8}
                fontFamily="mono"
                fontSize="sm"
              />
            </FormControl>

            <SimpleGrid columns={{ base: 1, sm: 2 }} spacing={4}>
              <FormControl>
                <FormLabel fontSize="sm">Priority</FormLabel>
                <NumberInput
                  value={priority}
                  onChange={setPriority}
                  min={-100}
                  max={100}
                >
                  <NumberInputField />
                  <NumberInputStepper>
                    <NumberIncrementStepper />
                    <NumberDecrementStepper />
                  </NumberInputStepper>
                </NumberInput>
                <FormHelperText>Higher runs first.</FormHelperText>
              </FormControl>

              <FormControl>
                <FormLabel fontSize="sm">Max attempts</FormLabel>
                <NumberInput
                  value={maxAttempts}
                  onChange={setMaxAttempts}
                  min={1}
                  max={20}
                >
                  <NumberInputField />
                  <NumberInputStepper>
                    <NumberIncrementStepper />
                    <NumberDecrementStepper />
                  </NumberInputStepper>
                </NumberInput>
              </FormControl>
            </SimpleGrid>

            <FormControl>
              <Flex align="center" justify="space-between">
                <FormLabel fontSize="sm" mb={0} htmlFor="schedule-later">
                  Run later
                </FormLabel>
                <Switch
                  id="schedule-later"
                  isChecked={scheduleLater}
                  onChange={(e) => setScheduleLater(e.target.checked)}
                />
              </Flex>
              {scheduleLater ? (
                <>
                  <Input
                    type="datetime-local"
                    mt={2}
                    value={runAt}
                    min={localInputValue(new Date())}
                    onChange={(e) => setRunAt(e.target.value)}
                  />
                  <FormHelperText>
                    {describeRunAt(runAt)} Held as <Code fontSize="xs">scheduled</Code>{" "}
                    until then — no worker will pick it up early.
                  </FormHelperText>
                </>
              ) : (
                <FormHelperText mt={2}>
                  Queued immediately, subject to priority.
                </FormHelperText>
              )}
            </FormControl>

            <FormControl>
              <FormLabel fontSize="sm">Idempotency key</FormLabel>
              <Input
                value={idempotencyKey}
                onChange={(e) => setIdempotencyKey(e.target.value)}
                placeholder="optional"
              />
              <FormHelperText>
                Reusing a key returns the original job instead of creating a duplicate.
              </FormHelperText>
            </FormControl>
          </Stack>
        </ModalBody>

        <ModalFooter gap={2}>
          <Button variant="ghost" onClick={onClose}>
            Cancel
          </Button>
          <Button colorScheme="blue" onClick={onSubmit} isLoading={busy}>
            Submit
          </Button>
        </ModalFooter>
      </ModalContent>
    </Modal>
  );
}
