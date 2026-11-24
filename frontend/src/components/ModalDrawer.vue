<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue'
defineProps<{ label: string; wide?: boolean }>()
const emit=defineEmits<{ close: [] }>()
const dialog=ref<HTMLDialogElement>()
let previous:HTMLElement|null=null
onMounted(()=>{previous=document.activeElement as HTMLElement;dialog.value?.showModal()})
onBeforeUnmount(()=>{dialog.value?.close();previous?.focus()})
function backdrop(event:MouseEvent){const bounds=dialog.value?.getBoundingClientRect();if(bounds&&(event.clientX<bounds.left||event.clientX>bounds.right||event.clientY<bounds.top||event.clientY>bounds.bottom))emit('close')}
</script>
<template><Teleport to="body"><dialog ref="dialog" :class="['drawer',{wide}]" :aria-label="label" @cancel.prevent="emit('close')" @click="backdrop"><button class="drawer-close icon-button" aria-label="关闭详情" autofocus @click="emit('close')">×</button><slot/></dialog></Teleport></template>
