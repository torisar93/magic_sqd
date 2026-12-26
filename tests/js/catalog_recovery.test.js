"use strict";
const vm = require("vm");
const { read, slice, assert } = require("./_util");

module.exports = async function () {
  const file = "app/web/frontend/js/screens/main_picker.js";
  const src = read(file);
  const reload = slice(src, "  async function reload(", "  function showStartupLoading()", file);
  const api = { scanner_list_cars: async () => { throw new Error("invalid date"); } };
  const ctx = { window: { pywebview: { api } }, console: { error() {} }, data: null, showBrandStep() {} };
  vm.runInNewContext(reload, ctx);
  assert(src.includes("await reload({ startup: true })"), "startup must allow sync on read failure");
  await ctx.reload({ startup: true });
  assert(ctx.data.readError && !ctx.data.brands.length, "sync can start with an unreadable local snapshot");
  api.scanner_list_cars = async () => ({ brands: [{ name: "Geely" }] });
  await ctx.reload();
  assert(!ctx.data.readError && ctx.data.brands[0].name === "Geely", "reload after sync");
};
