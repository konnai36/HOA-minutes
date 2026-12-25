const tree = document.querySelector('#meeting-tree');
const actions = document.querySelector('.tree-actions');
const groups = [...tree.querySelectorAll('details[data-group]')];
const storageKey = 'hoa-minutes:open-groups';
let saved = {};

try {
    saved = JSON.parse(sessionStorage.getItem(storageKey) || '{}') || {};
} catch {
    // The native disclosure controls still work when storage is unavailable.
}

for (const group of groups) {
    const id = group.dataset.group;
    if (Object.hasOwn(saved, id)) {
        group.open = saved[id] === true;
    }
    group.addEventListener('toggle', () => {
        saved[id] = group.open;
        try {
            sessionStorage.setItem(storageKey, JSON.stringify(saved));
        } catch {
            // No storage is needed for this page's current open state.
        }
    });
}

const target = /^#meeting-\d+$/.test(location.hash) && tree.querySelector(location.hash);
if (target) {
    let ancestor = target.parentElement;
    while (ancestor && ancestor !== tree) {
        if (ancestor.tagName === 'DETAILS') {
            ancestor.open = true;
        }
        ancestor = ancestor.parentElement;
    }
    target.scrollIntoView({ block: 'nearest' });
}

actions.hidden = false;
actions.addEventListener('click', (event) => {
    const action = event.target.dataset.tree;
    if (action) {
        for (const disclosure of tree.querySelectorAll('details')) {
            disclosure.open = action === 'open';
        }
    }
});
