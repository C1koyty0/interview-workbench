import { computed, ref, watchEffect } from 'vue'

type ThemePreference = 'light' | 'dark' | 'system'
const themeStorageName = 'interview-workbench-theme'
const systemTheme = window.matchMedia('(prefers-color-scheme: dark)')
const systemDark = ref(systemTheme.matches)

function readPreference(): ThemePreference {
  try {
    const saved = localStorage.getItem(themeStorageName)
    if (saved === 'light' || saved === 'dark') return saved
  } catch { /* Theme switching also works when browser storage is unavailable. */ }
  return 'system'
}

export const themePreference = ref<ThemePreference>(readPreference())
export const isDark = computed(() => themePreference.value === 'dark' || (themePreference.value === 'system' && systemDark.value))

systemTheme.addEventListener('change', event => { systemDark.value = event.matches })

watchEffect(() => {
  document.documentElement.dataset.theme = isDark.value ? 'dark' : 'light'
  try {
    localStorage.setItem(themeStorageName, themePreference.value)
  } catch { /* Keep the in-memory preference if storage is unavailable. */ }
})

export function toggleTheme() {
  themePreference.value = isDark.value ? 'light' : 'dark'
}
