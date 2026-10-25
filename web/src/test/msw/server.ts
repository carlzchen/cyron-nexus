import { setupServer } from "msw/node";
import { handlers } from "./handlers";

/** Shared MSW server: started by src/test/setup.ts for every test file. */
export const server = setupServer(...handlers);
