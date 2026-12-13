// Autopost external scheduler (P1.2c Option B): the Cloudflare Worker entry point. See README.md and lib.js.
// It exports only the Cron Trigger handler: no fetch() handler, so it cannot be called from the internet.
import { onSchedule } from "./lib.js";

export default {
  async scheduled(controller, env, ctx) {
    await onSchedule(controller.scheduledTime, env);
  },
};
