"use strict";
const vm = require("vm");
const { read, assert } = require("./_util");

module.exports = async function () {
  const window = { addEventListener() {} };
  const ctx = vm.createContext({ window, document: { querySelectorAll: () => [] } });
  const ui = read("app/web/frontend/js/catalog-ui.js");
  vm.runInContext(ui.replace("window.CatalogUI={", "window.CatalogUI={carKitLabel,"), ctx);
  vm.runInContext(read("app/web/frontend/js/client_config.js"), ctx);
  const label = window.CatalogUI.carKitLabel;
  const car = { brand: "Geely", name: "Monjaro", modification: "Дорест ОД" };
  const se = { ...car, modification: "SE" };
  const volga = { brand: "VOLGA", name: "C50", modification: null };
  assert(label([car]) === "", "без настроек меток нет");
  window.ClientConfig.apply({ settings: { carkit_models: ["Geely/Monjaro/Дорест ОД", "VOLGA/C50"] } });
  assert(label([car, se]) === "CarKit · 1/2", "частичная поддержка");
  assert(label([se]) === "" && label([car]) === "CarKit", "точное совпадение модификации");
  assert(label([volga]) === "CarKit", "модель без модификаций");
  assert(label([{ ...car, is_pending: true }]) === "", "заявка вне каталога");
  window.ClientConfig.apply({ settings: { carkit_models: "bad" } });
  assert(label([car]) === "", "неверная настройка не оставляет старые метки");
};
