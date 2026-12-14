// The full catalog is loaded with the authenticated workspace or the setup wizard.
import danish from "./locales/da.json";
import { registerTranslations } from "./startup-language";
registerTranslations(danish);
export * from "./startup-language";
