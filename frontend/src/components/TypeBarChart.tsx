"use client";

import { Box, Flex, Text, Tooltip, useColorModeValue } from "@chakra-ui/react";

import { JOB_TYPES, type Stats } from "@/lib/api";
import { SERIES_HEX } from "@/lib/chartColors";

const BAR_HEIGHT = 18; // thin mark; the row padding gives the hover target height

interface Props {
  stats: Stats | null;
}

export function TypeBarChart({ stats }: Props) {
  const mode = useColorModeValue("light", "dark");
  const trackColor = useColorModeValue("gray.100", "whiteAlpha.100");
  const mutedText = useColorModeValue("gray.500", "gray.400");

  const rows = JOB_TYPES.map((type) => ({
    type,
    value: stats?.by_type[type] ?? 0,
  }));
  const max = Math.max(...rows.map((r) => r.value), 1);
  const total = rows.reduce((sum, r) => sum + r.value, 0);

  if (stats !== null && total === 0) {
    return (
      <Flex h="150px" align="center" justify="center">
        <Text fontSize="sm" color={mutedText}>
          No jobs yet
        </Text>
      </Flex>
    );
  }

  return (
    <Box>
      {rows.map(({ type, value }) => (
        <Tooltip
          key={type}
          label={`${type}: ${value} job${value === 1 ? "" : "s"}`}
          placement="top"
        >
          <Flex align="center" gap={3} py={1.5} cursor="default">
            <Text
              fontSize="xs"
              w="62px"
              flexShrink={0}
              fontFamily="mono"
              color={mutedText}
            >
              {type}
            </Text>

            <Box flex={1} bg={trackColor} borderRadius="sm" h={`${BAR_HEIGHT}px`}>
              <Box
                h="100%"
                w={`${(value / max) * 100}%`}
                minW={value > 0 ? "3px" : "0"}
                bg={SERIES_HEX[mode]}
                /* Rounded only on the data end; the origin stays square against
                   the baseline so bars share a common start. */
                borderLeftRadius="sm"
                borderRightRadius="4px"
                transition="width 240ms ease"
              />
            </Box>

            {/* Value sits outside the bar, so it can never be clipped by a
                short one. */}
            <Text
              fontSize="sm"
              fontWeight="semibold"
              w="46px"
              textAlign="right"
              flexShrink={0}
              sx={{ fontVariantNumeric: "tabular-nums" }}
            >
              {value.toLocaleString()}
            </Text>
          </Flex>
        </Tooltip>
      ))}
    </Box>
  );
}
