import { defineStore } from 'pinia'
import { ref } from 'vue'

export const useNotifications = defineStore('notifications', () => {
  const message = ref('')
  const error = ref(false)
  let timer: ReturnType<typeof setTimeout> | undefined
  function show(text: string, isError = false) {
    message.value = text
    error.value = isError
    clearTimeout(timer)
    timer = setTimeout(() => { message.value = '' }, isError ? 10000 : 4500)
  }
  return { message, error, show }
})
