"use client";

import {
  Box,
  Flex,
  HStack,
  Text,
  Tooltip,
  useColorModeValue,
} from "@chakra-ui/react";

import { STATUS_ORDER, type JobStatus, type Stats } from "@/lib/api";
import { STATUS_HEX } from "@/lib/chartColors";

const SIZE = 190;
const THICKNESS = 24; // also the hover hit-band; keep it finger-sized
const GAP_PX = 2; // surface showing between fills, instead of borders
const LABEL_MIN_SHARE = 0.1; // below this a label cannot sit in the arc

interface Props {
  stats: Stats | null;
}

export function StatusDonut({ stats }: Props) {
  const mode = useColorModeValue("light", "dark");
  const trackColor = useColorModeValue("gray.100", "whiteAlpha.200");
  const mutedText = useColorModeValue("gray.500", "gray.400");
  const onMarkText = useColorModeValue("#FFFFFF", "#1A202C");

  const radius = (SIZE - THICKNESS) / 2;
  const circumference = 2 * Math.PI * radius;
  const centre = SIZE / 2;

  // Zero-count statuses are dropped: in practice this renders 3-4 segments
  // rather than 6, which is what keeps neighbouring hues tellable apart.
  const segments = STATUS_ORDER.map((status) => ({
    status,
    value: stats?.by_status[status] ?? 0,
  })).filter((s) => s.value > 0);

  const total = segments.reduce((sum, s) => sum + s.value, 0);

  if (stats !== null && total === 0) {
    return (
      <Flex h={`${SIZE}px`} align="center" justify="center" direction="column">
        <Box
          w="120px"
          h="120px"
          borderRadius="full"
          borderWidth={`${THICKNESS / 2}px`}
          borderColor={trackColor}
        />
        <Text fontSize="sm" color={mutedText} mt={3}>
          No jobs yet
        </Text>
      </Flex>
    );
  }

  let consumed = 0;
  const arcs = segments.map(({ status, value }) => {
    const share = value / (total || 1);
    const length = share * circumference;
    const midAngle = ((consumed + length / 2) / circumference) * 360 - 90;
    const rad = (midAngle * Math.PI) / 180;
    const arc = {
      status,
      value,
      share,
      // Shortening the dash by the gap is what separates neighbouring fills.
      dash: Math.max(length - GAP_PX, 0.5),
      offset: -consumed,
      labelX: centre + radius * Math.cos(rad),
      labelY: centre + radius * Math.sin(rad),
    };
    consumed += length;
    return arc;
  });

  return (
    <Flex gap={6} align="center" wrap="wrap" justify="center">
      <Box position="relative" flexShrink={0}>
        <svg
          width={SIZE}
          height={SIZE}
          viewBox={`0 0 ${SIZE} ${SIZE}`}
          role="img"
          aria-label={`Jobs by status: ${segments
            .map((s) => `${s.status} ${s.value}`)
            .join(", ")}`}
        >
          <circle
            cx={centre}
            cy={centre}
            r={radius}
            fill="none"
            stroke="currentColor"
            strokeWidth={THICKNESS}
            opacity={0.08}
          />
          {arcs.map((arc) => (
            <g key={arc.status}>
              <title>
                {`${arc.status}: ${arc.value} (${Math.round(arc.share * 100)}%)`}
              </title>
              <circle
                cx={centre}
                cy={centre}
                r={radius}
                fill="none"
                stroke={STATUS_HEX[arc.status][mode]}
                strokeWidth={THICKNESS}
                strokeDasharray={`${arc.dash} ${circumference - arc.dash}`}
                strokeDashoffset={arc.offset}
                transform={`rotate(-90 ${centre} ${centre})`}
                pointerEvents="stroke"
                style={{ cursor: "default" }}
              />
              {/* Direct label only where the arc can actually hold it. */}
              {arc.share >= LABEL_MIN_SHARE && (
                <text
                  x={arc.labelX}
                  y={arc.labelY}
                  textAnchor="middle"
                  dominantBaseline="central"
                  fontSize="11"
                  fontWeight="600"
                  fill={onMarkText}
                  pointerEvents="none"
                >
                  {Math.round(arc.share * 100)}%
                </text>
              )}
            </g>
          ))}
        </svg>

        <Flex
          position="absolute"
          inset={0}
          direction="column"
          align="center"
          justify="center"
          pointerEvents="none"
        >
          <Text fontSize="3xl" fontWeight="bold" lineHeight="1">
            {total.toLocaleString()}
          </Text>
          <Text fontSize="xs" color={mutedText}>
            jobs
          </Text>
        </Flex>
      </Box>

      {/* The legend doubles as the table view: name and count for every segment,
          so nothing here is readable by colour alone. */}
      <Box minW="150px">
        {segments.map(({ status, value }) => (
          <Tooltip
            key={status}
            label={`${Math.round((value / total) * 100)}% of all jobs`}
            placement="right"
          >
            <HStack spacing={2} py={1} cursor="default">
              <Box
                w="10px"
                h="10px"
                borderRadius="sm"
                bg={STATUS_HEX[status as JobStatus][mode]}
                flexShrink={0}
              />
              <Text fontSize="sm" flex={1}>
                {status}
              </Text>
              <Text fontSize="sm" fontWeight="semibold" sx={{ fontVariantNumeric: "tabular-nums" }}>
                {value.toLocaleString()}
              </Text>
            </HStack>
          </Tooltip>
        ))}
      </Box>
    </Flex>
  );
}
