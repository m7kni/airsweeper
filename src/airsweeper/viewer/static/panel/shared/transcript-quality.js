// Speech models report values on their own scales. Do not turn them into percentages or tiers.
export const QUALITY_NOTE = "Transcript scores and segment confidence are model-specific. They are not probabilities and cannot be compared across models.";

export function transcriptScore(reading) {
  if (reading?.state !== "done" || !reading.model || !Number.isFinite(reading.score)) return null;
  const model = reading.version ? `${reading.model}, version ${reading.version}` : reading.model;
  return `Transcript score ${reading.score} (${model})`;
}

export function segmentConfidence({ confidence }) {
  if (confidence === null) return "Segment confidence not reported";
  return Number.isFinite(confidence) ? `Segment confidence ${confidence}` : null;
}

/** A compact pill label and the full model-specific detail for its tooltip. */
export function transcriptPill(reading, prefix = "") {
  const detail = transcriptScore(reading);
  if (!detail) return null;
  return {
    label: `Confidence ${reading.score}`,
    detail: prefix ? `${prefix}: ${detail}` : detail,
  };
}

export function segmentPill({ confidence }) {
  const detail = segmentConfidence({ confidence });
  if (!detail) return null;
  return {
    label: Number.isFinite(confidence) ? `Confidence ${confidence}` : "Confidence n/a",
    detail,
  };
}
