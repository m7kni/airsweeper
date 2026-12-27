// Buttons that act on items. Each is one file in actions/, whose default export is null until it is
// built, or has:
//   label(target)    the words on the button, such as "Tag 15 items"
//   run(target)      what it does
//   applies(target)  optional. false leaves the button out
//   icon             optional
//
// target is {items: [{key, rec}], count, address}. items is null when the target is every match of
// the address. count is then the exact number, or null if it is not known. marker and freeze are the
// list that is on the page and the service that writes every match down, which also counts them.
import { button } from "./parts.js";

let actions = [];

/** list holds [name, action]. */
export const setActions = (list) => (actions = list.filter(([, action]) => action));

/** A narrower target for one action applies to its label and its click alike. */
export const actionButtons = (target, { cls = "small", targets = {} } = {}) =>
  actions.flatMap(([name, action]) => {
    const given = Object.hasOwn(targets, name) ? targets[name] : target;
    if (!given || !(action.applies?.(given) ?? true)) return [];
    return button(action.label(given), () => action.run(given), { name, icon: action.icon, cls });
  });
