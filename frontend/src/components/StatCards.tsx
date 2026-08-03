"use client";

import {
  Box,
  Card,
  CardBody,
  SimpleGrid,
  Skeleton,
  Stat,
  StatLabel,
  StatNumber,
  useColorModeValue,
} from "@chakra-ui/react";

import type { JobStatus, Stats } from "@/lib/api";
import { STATUS_HEX } from "@/lib/chartColors";

interface Props {
  stats: Stats | null;
}

const CARDS: { label: string; status: JobStatus | null }[] = [
  { label: "Total jobs", status: null },
  { label: "Pending", status: "pending" },
  { label: "Processing", status: "processing" },
  { label: "Completed", status: "completed" },
  { label: "Failed", status: "failed" },
];

export function StatCards({ stats }: Props) {
  const mode = useColorModeValue("light", "dark");
  const labelColor = useColorModeValue("gray.500", "gray.400");

  return (
    <SimpleGrid columns={{ base: 2, md: 3, lg: 5 }} spacing={4}>
      {CARDS.map(({ label, status }) => {
        const value =
          stats === null
            ? null
            : status === null
              ? stats.total
              : (stats.by_status[status] ?? 0);
        const accent = status ? STATUS_HEX[status][mode] : undefined;

        return (
          <Card key={label} size="sm" overflow="hidden">
            {/* A hairline of the status colour ties the card to its donut
                segment; the label carries the meaning, not the colour. The
                total card gets a transparent one so all cards stay aligned. */}
            <Box bg={accent ?? "transparent"} h="3px" />
            <CardBody>
              <Stat>
                <StatLabel fontSize="xs" color={labelColor} fontWeight="medium">
                  {label}
                </StatLabel>
                {value === null ? (
                  <Skeleton height="28px" mt={1} maxW="60px" />
                ) : (
                  /* Proportional figures: tabular-nums makes large standalone
                     numbers look loose. */
                  <StatNumber fontSize="2xl" lineHeight="1.2">
                    {value.toLocaleString()}
                  </StatNumber>
                )}
              </Stat>
            </CardBody>
          </Card>
        );
      })}
    </SimpleGrid>
  );
}
