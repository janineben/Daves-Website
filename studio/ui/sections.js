"use strict";

// Fields change the same private draft as the gallery editor. Rebuild forms only
// after a structural edit so typing, selection, and browser undo keep working.
window.StudioSections = (() => {
  const titles = {index: "Home", bio: "Bio", paintings: "Paintings", drawings: "Drawings",
    sculptures: "Sculptures", multimedia: "Multimedia", projects: "Projects", cv: "CV", contact: "Contact"};
  let editor;

  function node(tag, className = "", text = "") {
    const element = document.createElement(tag);
    element.className = className;
    if (text) element.textContent = text;
    return element;
  }

  function button(text, action, label = text) {
    const element = node("button", "section-action", text);
    element.type = "button";
    element.setAttribute("aria-label", label);
    element.onclick = action;
    return element;
  }

  function field(label, object, key, {rows, max, hint, placeholder} = {}) {
    const wrapper = node("label", "section-field");
    const control = node(rows ? "textarea" : "input");
    control.value = object[key] ?? "";
    if (rows) control.rows = rows;
    if (max) control.maxLength = max;
    if (placeholder) control.placeholder = placeholder;
    control.oninput = () => {
      object[key] = control.value;
      editor.changed();
    };
    wrapper.append(node("span", "", label), control);
    if (hint) wrapper.append(node("small", "", hint));
    return wrapper;
  }

  function photoPicker(label, options = {}, uploaded) {
    const holder = node("div", "section-photo-picker");
    const input = node("input");
    input.type = "file";
    input.accept = "image/jpeg,image/png,image/webp";
    input.setAttribute("aria-label", label);
    input.hidden = true;
    input.onchange = async () => {
      const file = input.files[0];
      input.value = "";
      if (!file) return;
      const page = editor.section;
      const next = await editor.upload(file, {section: page, ...options});
      if (next && page === editor.section) uploaded?.();
    };
    holder.append(button(label, () => input.click()), input);
    return holder;
  }

  function linkField(item) {
    const wrapper = field("Link address", item, "url", {
      max: 2048, placeholder: "Email address or website link"
    });
    const input = wrapper.querySelector("input");
    const save = input.oninput;
    input.oninput = () => {
      save();
      const value = input.value.trim();
      if (/^[^\s:@/]+@[^\s@/]+\.[^\s@/]+$/.test(value)) item.url = "mailto:" + value;
      else if (/^(?:[\w-]+\.)+[a-z]{2,}(?:[/?#][^\s]*)?$/i.test(value)) item.url = "https://" + value;
    };
    input.onblur = () => { input.value = item.url; };
    return wrapper;
  }

  function refresh(focusKey) {
    editor.changed();
    render(editor);
    if (focusKey) {
      const target = document.getElementById(focusKey);
      const options = target?.closest(".row-options");
      if (target?.matches("button, select") && options) {
        options.open = true;
        (target.disabled ? options.querySelector("summary") : target).focus();
      } else {
        (target?.querySelector("input:not([hidden]), textarea, select, button") || target)?.focus();
      }
    }
  }

  function orderActions(list, index, kind, keyAt, {scope = "", placement, allowed = () => true} = {}) {
    const options = node("details", "row-options");
    const noun = kind.replace(/^CV |^contact /, "");
    const summary = node("summary", "", noun[0].toUpperCase() + noun.slice(1) + " options");
    summary.setAttribute("aria-label", summary.textContent + ", " + (index + 1) + " of " + list.length + scope);
    summary.id = keyAt(index) + "-options";
    const controls = node("div", "section-row-actions");
    const move = (step, name, suffix) => {
      let to = index + step;
      while (to >= 0 && to < list.length && !allowed(list[to])) to += step;
      const choice = button(name, () => {
        [list[index], list[to]] = [list[to], list[index]];
        refresh(keyAt(to) + suffix);
      });
      choice.id = keyAt(index) + suffix;
      choice.disabled = to < 0 || to >= list.length;
      return choice;
    };
    const remove = button("Remove", () => {
      if (window.confirm("Remove this " + kind + " from your draft?")) {
        list.splice(index, 1);
        let next = list.findIndex((item, i) => i >= index && allowed(item));
        if (next < 0) next = list.findLastIndex(allowed);
        refresh(next < 0 ? keyAt("add") : keyAt(next) + "-options");
      }
    }, "Remove " + kind);
    controls.append(move(-1, "Move up", "-up"), move(1, "Move down", "-down"), remove);
    options.append(summary);
    if (placement) options.append(placement);
    options.append(controls);
    return options;
  }

  function home(main) {
    const {draft, state} = editor;
    const figure = node("figure", "home-studio-photo");
    const picture = node("img");
    picture.src = editor.mediaUrl(draft.home);
    picture.alt = draft.homeAlt || "Featured homepage photograph";
    figure.append(picture);

    const dialog = node("dialog", "home-picker");
    dialog.setAttribute("aria-labelledby", "home-picker-title");
    const heading = node("h2", "", "Choose a homepage photo");
    heading.id = "home-picker-title";
    const header = node("div", "home-picker-header");
    const cancel = button("Cancel", () => dialog.close());
    header.append(heading, cancel);
    const upload = node("input");
    upload.type = "file";
    upload.accept = "image/jpeg,image/png,image/webp";
    upload.hidden = true;
    upload.onchange = async () => {
      const file = upload.files[0];
      upload.value = "";
      if (!file) return;
      dialog.close();
      await editor.upload(file, {section: "index"});
      document.getElementById("home-image-choice")?.focus({preventScroll: true});
    };
    const collection = node("div", "home-picker-collection");
    dialog.append(header, button("Upload a photo", () => upload.click()), upload, collection);

    function fillChoices() {
      const seen = new Set();
      function addGroup(name, works) {
        const group = node("div", "home-picker-grid");
        for (const work of works) {
          if (seen.has(work.id) || work.id.startsWith("placeholder-")) continue;
          seen.add(work.id);
          const current = work.id === draft.home;
          const title = work.title || "Untitled";
          const option = node("button", "home-picker-option");
          option.type = "button";
          const thumb = node("img");
          thumb.alt = "";
          thumb.loading = "lazy";
          thumb.src = editor.mediaUrl(work.id);
          option.append(thumb, node("span", "home-picker-name", title));
          if (current) {
            option.setAttribute("aria-current", "true");
            option.append(node("span", "home-picker-current", "Current photo"));
          }
          option.onclick = () => {
            dialog.close();
            if (current) return;
            draft.home = work.id;
            draft.homeAlt = work.alt || work.title || "";
            draft.homeCaption = work.caption || "";
            refresh("home-image-choice");
          };
          group.append(option);
        }
        if (group.childElementCount) collection.append(node("h3", "", name), group);
      }
      const galleries = {paintings: draft.works, ...draft.galleries};
      const homePhotos = [{id: state.originalHome, title: "Original homepage photo", alt: "Dave Jaros"}];
      const isGalleryPhoto = Object.values(galleries).some(works => works.some(work => work.id === draft.home));
      if (draft.home !== state.originalHome && !isGalleryPhoto) {
        homePhotos.push({id: draft.home, title: "Uploaded homepage photo", alt: draft.homeAlt});
      }
      addGroup("Home", homePhotos);
      for (const [page, works] of Object.entries(galleries)) addGroup(titles[page], works);
    }

    const change = button("Change photo", () => {
      if (!collection.childElementCount) fillChoices();
      dialog.showModal();
    });
    change.id = "home-image-choice";
    change.setAttribute("aria-haspopup", "dialog");
    const settings = node("div", "home-studio-settings");
    const photoControl = node("div", "home-studio-control");
    photoControl.append(node("h2", "", "Homepage photo"), change);
    settings.append(photoControl,
      field("Caption", draft, "homeCaption", {rows: 2, max: 3000}),
      field("Image description", draft, "homeAlt", {rows: 2, max: 1000}));
    const group = node("div", "home-studio");
    group.append(figure, settings);
    main.append(group, dialog);
  }

  function bio(main) {
    main.append(field("Artist statement", editor.draft, "bio", {
      rows: 15, hint: "Leave a blank line between paragraphs."
    }));
  }

  function cv(main) {
    const groups = editor.draft.cv;
    const groupKey = i => "cv-group-" + i;
    groups.forEach((group, index) => {
      const section = node("section", "cv-studio-section");
      section.id = groupKey(index);
      section.append(field("Section heading", group, "title", {max: 250}),
        orderActions(groups, index, "CV section", groupKey));
      const rowKey = i => section.id + "-entry-" + i;
      group.entries.forEach((entry, i) => {
        const row = node("div", "cv-studio-entry");
        row.id = rowKey(i);
        row.append(field("Year", entry, "year", {max: 60}),
          field("Entry", entry, "description", {rows: 2}),
          orderActions(group.entries, i, "CV entry", rowKey, {scope: " in section " + (index + 1)}));
        section.append(row);
      });
      const addEntry = button("Add entry", () => {
        group.entries.push({year: "", description: ""});
        refresh(rowKey(group.entries.length - 1));
      }, "Add entry to " + (group.title || "section"));
      addEntry.id = rowKey("add");
      section.append(addEntry);
      main.append(section);
    });
    const addSection = button("Add CV section", () => {
      groups.push({title: "", entries: []});
      refresh(groupKey(groups.length - 1));
    });
    addSection.id = groupKey("add");
    main.append(addSection);
  }

  function contact(main) {
    const links = editor.draft.contact;
    const key = i => "contact-link-" + i;
    links.forEach((link, i) => {
      const row = node("div", "contact-studio-row");
      row.id = key(i);
      row.append(field("Display text", link, "label", {placeholder: "Email or website name"}),
        linkField(link),
        orderActions(links, i, "contact link", key));
      main.append(row);
    });
    const addLink = button("Add contact link", () => {
      links.push({label: "", url: ""});
      refresh(key(links.length - 1));
    });
    addLink.id = key("add");
    main.append(addLink);
  }

  function extras(panel, open) {
    const {draft, section} = editor;
    const blocks = draft.extras[section];
    const details = node("details", "page-additions");
    details.open = open;
    const summary = node("summary", "", "Page additions");
    details.append(summary);
    const key = i => "extra-block-" + i;
    const focusCaption = i => document.getElementById(key(i))?.querySelector("textarea")?.focus();
    for (const place of ["before", "after"]) {
      blocks.forEach((block, i) => {
        if (block.position !== place) return;
        const row = node("div", "extra-studio-row");
        row.id = key(i);
        if (block.type === "image") {
          const image = node("img", "extra-studio-image");
          image.src = editor.mediaUrl(block.id);
          image.alt = block.alt || "";
          row.append(image, photoPicker("Replace this photo", {extra: true, replace: block.id}, () => focusCaption(i)),
            field("Photo caption", block, "caption", {rows: 2, max: 3000}),
            field("Image description", block, "alt", {rows: 2, max: 1000}));
        } else if (block.type === "link") {
          row.append(field("Link text", block, "text", {placeholder: "Watch the film"}),
            linkField(block));
        } else {
          const isHeading = block.type === "heading";
          row.append(field(isHeading ? "Heading" : "Text", block, "text", {rows: isHeading ? 0 : 4}));
        }
        const placement = node("label", "section-field placement");
        const select = node("select");
        for (const [value, text] of [["before", "Before the main content"], ["after", "After the main content"]]) {
          const option = node("option", "", text);
          option.value = value;
          select.append(option);
        }
        select.value = place;
        select.id = key(i) + "-placement";
        select.onchange = () => { block.position = select.value; refresh(select.id); };
        placement.append(node("span", "", "On this page"), select);
        row.append(orderActions(blocks, i, block.type === "image" ? "photo" : block.type,
          key, {placement, allowed: other => other.position === block.position}));
        details.append(row);
      });
    }
    const add = node("div", "extra-studio-actions");
    add.id = key("add");
    for (const [type, label] of [["text", "Add text"], ["heading", "Add heading"], ["link", "Add link"]]) {
      add.append(button(label, () => {
        const block = {type, text: "", position: "after"};
        if (type === "link") block.url = "";
        blocks.push(block);
        refresh(key(blocks.length - 1));
      }));
    }
    add.append(photoPicker("Add photo", {extra: true}, () => focusCaption(editor.draft.extras[section].length - 1)));
    details.append(add);
    panel.append(details);
  }

  function render(context) {
    const main = document.getElementById("section-editor");
    const panel = document.getElementById("section-extras");
    const wasOpen = editor?.section === context.section && Boolean(panel.querySelector("details")?.open);
    editor = context;
    main.replaceChildren();
    panel.replaceChildren();
    const renderMain = {index: home, bio, cv, contact}[editor.section];
    main.hidden = !renderMain;
    if (renderMain) renderMain(main);
    extras(panel, wasOpen);
  }
  return {render};
})();
