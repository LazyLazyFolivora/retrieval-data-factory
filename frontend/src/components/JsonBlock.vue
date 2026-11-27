<script setup lang="ts">
defineProps<{ value: unknown; label?: string; open?: boolean }>()
</script>
<template><details class="json-block" :open="open"><summary>{{ label ?? '查看结构化内容' }}</summary><pre>{{ JSON.stringify(value, null, 2) }}</pre></details></template>
