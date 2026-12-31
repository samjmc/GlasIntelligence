<template>
  <!-- Automatic quality check of the finished report (backend/app/services/report_quality_check.py).
       Reports finished before the check existed have no result, and show nothing. -->
  <div
    v-if="status"
    class="quality-check"
    :class="`quality-${status}`"
    data-test="quality-check"
  >
    <button
      v-if="findings.length"
      type="button"
      class="quality-toggle"
      :aria-expanded="String(expanded)"
      :aria-controls="listId"
      data-test="quality-toggle"
      @click="expanded = !expanded"
    >
      <span
        class="quality-icon"
        aria-hidden="true"
      >{{ icon }}</span>
      <span class="quality-label">{{ label }}</span>
      <span
        class="quality-chevron"
        aria-hidden="true"
      >{{ expanded ? '▴' : '▾' }}</span>
    </button>
    <span
      v-else
      class="quality-toggle"
      data-test="quality-label"
    >
      <span
        class="quality-icon"
        aria-hidden="true"
      >{{ icon }}</span>
      <span class="quality-label">{{ label }}</span>
    </span>
    <ul
      v-if="expanded && findings.length"
      :id="listId"
      class="quality-findings"
      data-test="quality-findings"
    >
      <li
        v-for="(finding, idx) in findings"
        :key="idx"
        class="quality-finding"
        :class="`quality-finding-${finding.severity}`"
      >
        <strong class="quality-severity">{{ finding.severity === 'fail' ? 'Problem' : 'Warning' }}:</strong>
        {{ finding.message }}
        <q
          v-if="finding.excerpt"
          class="quality-excerpt"
        >{{ finding.excerpt }}</q>
      </li>
    </ul>
  </div>
</template>

<script setup>
import { computed, ref } from 'vue'

const props = defineProps({
  // { status: 'pass' | 'warn' | 'fail', findings: [{ check, severity, message, excerpt }] } or null
  qualityCheck: { type: Object, default: null },
})

const expanded = ref(false)
const listId = `quality-findings-${Math.random().toString(36).slice(2, 9)}`

const status = computed(() => {
  const s = props.qualityCheck?.status
  return ['pass', 'warn', 'fail'].includes(s) ? s : null
})
const findings = computed(() => props.qualityCheck?.findings || [])
const failures = computed(() => findings.value.filter(f => f.severity === 'fail'))
const warnings = computed(() => findings.value.filter(f => f.severity !== 'fail'))

const plural = (n, word) => `${n} ${word}${n === 1 ? '' : 's'}`

const label = computed(() => {
  if (status.value === 'pass') return 'Quality check passed'
  if (status.value === 'warn') return plural(warnings.value.length, 'warning')
  const first = failures.value[0]?.message || 'problems found'
  const more = findings.value.length > 1 ? ` (+${findings.value.length - 1} more)` : ''
  return `Failed: ${first}${more}`
})

const icon = computed(() => ({ pass: '✓', warn: '!', fail: '✕' })[status.value])
</script>

<style scoped>
.quality-check {
  margin: 0 0 16px 0;
  font-size: 13px;
}
.quality-toggle {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  max-width: 100%;
  padding: 4px 10px;
  border: 1px solid currentColor;
  border-radius: 999px;
  background: transparent;
  font: inherit;
  color: inherit;
  text-align: left;
  cursor: pointer;
}
span.quality-toggle {
  cursor: default;
}
.quality-toggle:focus-visible {
  outline: 2px solid #2563eb;
  outline-offset: 2px;
}
.quality-icon {
  font-weight: 700;
}
.quality-pass {
  color: #166534;
}
.quality-warn {
  color: #92400e;
}
.quality-fail {
  color: #991b1b;
}
.quality-findings {
  margin: 8px 0 0 0;
  padding: 10px 14px 10px 28px;
  border-left: 3px solid currentColor;
  background: #f9fafb;
  color: #374151;
  line-height: 1.5;
}
.quality-finding + .quality-finding {
  margin-top: 6px;
}
.quality-excerpt {
  display: block;
  margin-top: 2px;
  color: #6b7280;
  font-style: italic;
  word-break: break-word;
}
</style>
