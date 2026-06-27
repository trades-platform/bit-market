import { createApp } from "vue"
import { pinia } from "./stores"
import router from "./router"
import App from "./App.vue"
import { setupAppHeight } from "./utils/appHeight"
import "./style.css"

// Measure the real mobile viewport before mount so the app shell never flashes
// at the wrong height (and so it's correct even if Vue errors out later).
setupAppHeight()
createApp(App).use(pinia).use(router).mount("#app")
