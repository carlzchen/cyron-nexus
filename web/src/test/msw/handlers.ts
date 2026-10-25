import { http, HttpResponse } from "msw";
import type { Schemas } from "@/api/client";

export const meFixture: Schemas["Me"] = {
  user_id: "11111111-1111-4111-8111-111111111111",
  display_name: "测试用户",
  org: {
    id: "22222222-2222-4222-8222-222222222222",
    code: "dev-org",
    name: "演示机构",
  },
  roles: ["analyst", "reviewer"],
  groups: [
    {
      id: "33333333-3333-4333-8333-333333333333",
      code: "g1",
      name: "项目组一",
    },
  ],
};

/**
 * Shared MSW handler registry.
 *
 * Page tests add their own handlers in their page directory and register them
 * for one test with `server.use(...)`; they must not edit this file.
 */
export const handlers = [http.get("/api/v1/me", () => HttpResponse.json(meFixture))];
