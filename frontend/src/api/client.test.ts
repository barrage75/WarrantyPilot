import { afterEach, expect, it, vi } from "vitest";
import { client, localRequest, resetDemo, unwrap } from "./client";
afterEach(() => vi.unstubAllGlobals());
it("unwraps a typed response", async () => expect(await unwrap({ data: [], response: new Response("[]") })).toEqual([]));
it("rejects API errors", async () => expect(unwrap({ error: "missing", response: new Response("", { status: 404 }) })).rejects.toMatchObject({ status: 404 }));
it("fetches local contracts", async () => { vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response('{"paused":false}'))); expect(await localRequest("/agent/status")).toEqual({ paused: false }); });
it("reports local failure", async () => { vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response("failed", { status: 500 }))); await expect(localRequest("/agent/status")).rejects.toMatchObject({ status: 500 }); });

it("drains in-flight API reads and holds new ones until demo reset finishes", async () => {
 let finishRead!: (response: Response) => void;
 let finishReset!: (response: Response) => void;
 const read = new Promise<Response>(resolve => { finishRead = resolve; });
 const resetResponse = new Promise<Response>(resolve => { finishReset = resolve; });
 const fetch = vi.fn()
  .mockReturnValueOnce(read)
  .mockReturnValueOnce(resetResponse)
  .mockResolvedValueOnce(Response.json({ paused: false }));
 vi.stubGlobal("fetch", fetch);

 const notifications = client.GET("/api/notifications");
 const reset = resetDemo();
 const status = localRequest("/agent/status");
 expect(fetch).toHaveBeenCalledTimes(1);

 finishRead(Response.json([]));
 await notifications;
 expect(fetch).toHaveBeenCalledTimes(2);
 expect(fetch).toHaveBeenLastCalledWith("/api/demo/reset", expect.objectContaining({ method: "POST", body: '{"confirm":"RESET"}' }));

 finishReset(Response.json({ status: "reset" }));
 await expect(reset).resolves.toEqual({ status: "reset" });
 await expect(status).resolves.toEqual({ paused: false });
 expect(fetch).toHaveBeenCalledTimes(3);
});
