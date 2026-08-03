import type { JobStatus } from "@/lib/api";

/**
 * Status palette for the charts — the same hues the table badges use, so a
 * colour means one thing everywhere in the app.
 *
 * These were run through the dataviz colour validator (all-pairs, both modes).
 * A six-slot *categorical* palette would fail, and no reassignment fixes it:
 * deuteranopia collapses the red/green/orange axis, and completed=green /
 * failed=red are conventions worth more than a passing score. This is a status
 * palette, which is exempt from the categorical checks on the condition that it
 * never encodes by colour alone. So the donut ships:
 *
 *   - a legend giving every segment its name, count and share
 *   - direct labels on segments with room for them
 *   - a hover tooltip naming the segment
 *   - zero-count statuses omitted, so 3-4 segments show in practice, not 6
 *   - 2px surface gaps between segments rather than borders
 *
 * The residual weak pair is failed(red) vs cancelled(orange) under deuteranopia.
 * Both always carry a text label, so they are never told apart by hue alone.
 *
 * Dark values are separately chosen steps validated against the dark surface,
 * not a mechanical lightening of the light ones.
 */
export const STATUS_HEX: Record<JobStatus, { light: string; dark: string }> = {
  scheduled: { light: "#805AD5", dark: "#B794F4" },
  pending: { light: "#718096", dark: "#A0AEC0" },
  processing: { light: "#3182CE", dark: "#63B3ED" },
  completed: { light: "#38A169", dark: "#68D391" },
  failed: { light: "#E53E3E", dark: "#FC8181" },
  cancelled: { light: "#DD6B20", dark: "#F6AD55" },
};

/**
 * Job type is one series over nominal categories, so every bar takes the same
 * colour — a hue per bar would double-encode length as colour and burn the only
 * free channel on information the bar already shows. Identity comes from the
 * axis label. Deliberately not a status hue: these bars are not a state.
 */
export const SERIES_HEX = { light: "#5A67D8", dark: "#7F9CF5" };
