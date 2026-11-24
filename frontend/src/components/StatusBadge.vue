<script setup lang="ts">
import { statusNames } from '../api'
defineProps<{ status: string }>()
</script>
<template><span :class="['status-badge', status]"><i />{{ statusNames[status] ?? status }}</span></template>
