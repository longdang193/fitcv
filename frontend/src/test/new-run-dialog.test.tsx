import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import React, { act } from "react";
import { createRoot, Root } from "react-dom/client";
import { NewRunDialog, filterEligibleRunProfiles } from "../features/runs/new-run-dialog";
import { CandidateProfile } from "../features/candidate-profile/types";
import { apiClient, ApiClientError } from "../lib/api-client";

interface MiniElement {
  nodeType: number;
  tagName: string;
  nodeName: string;
  children: MiniElement[];
  childNodes: any[];
  attributes: Record<string, string>;
  style: Record<string, any>;
  _listeners: Record<string, Array<(ev: any) => void>>;
  _textContent?: string;
  ownerDocument: any;
  parentNode: any;
  type?: string;
  name?: string;
  value: string;
  defaultValue?: string;
  selected?: boolean;
  defaultSelected?: boolean;
  checked?: boolean;
  defaultChecked?: boolean;
  disabled?: boolean;
  open?: boolean;
  files?: File[] | null;
  className?: string;
  id?: string;
  textContent: string;
  readonly options: MiniElement[];
  showModal: () => void;
  close: () => void;
  focus: () => void;
  getBoundingClientRect: () => { top: number; left: number; width: number; height: number };
  appendChild: (child: any) => any;
  insertBefore: (child: any, ref: any) => any;
  removeChild: (child: any) => any;
  setAttribute: (k: string, v: string) => void;
  getAttribute: (k: string) => string | null;
  removeAttribute: (k: string) => void;
  addEventListener: (type: string, fn: (ev: any) => void) => void;
  removeEventListener: (type: string, fn: (ev: any) => void) => void;
  attachEvent: () => void;
  detachEvent: () => void;
  dispatchEvent: (ev: any) => boolean;
  contains: (el: any) => boolean;
  querySelectorAll: (selector: string) => MiniElement[];
  querySelector: (selector: string) => MiniElement | null;
}

function createMountedTestDom() {
  class FakeHTMLElement {
    private _value = "";
    private _checked = false;
    get value(): string {
      return this._value;
    }
    set value(v: string) {
      this._value = String(v ?? "");
    }
    get checked(): boolean {
      return this._checked;
    }
    set checked(v: boolean) {
      this._checked = Boolean(v);
    }
  }

  const doc: any = {
    nodeType: 9,
    defaultView: globalThis,
    _listeners: {} as Record<string, Array<(ev: any) => void>>,
    activeElement: null,
    visibilityState: "visible",
    oninput: null,
    onchange: null,
    addEventListener(type: string, fn: (ev: any) => void) {
      (this._listeners[type] ||= []).push(fn);
    },
    removeEventListener(type: string, fn: (ev: any) => void) {
      this._listeners[type] = (this._listeners[type] || []).filter((f: any) => f !== fn);
    },
    createTextNode(t: string) {
      return {
        nodeType: 3,
        nodeValue: String(t),
        data: String(t),
        ownerDocument: doc,
        parentNode: null,
      };
    },
    createComment(t: string) {
      return { nodeType: 8, nodeValue: String(t), ownerDocument: doc, parentNode: null };
    },
    createElementNS(_ns: string, tag: string) {
      return doc.createElement(tag);
    },
    createDocumentFragment() {
      const frag = doc.createElement("#frag");
      frag.nodeType = 11;
      return frag;
    },
    createEvent() {
      return { initEvent() {} };
    },
    createElement(tag: string): MiniElement {
      const descriptorSource: Omit<MiniElement, "value" | "checked"> = {
        nodeType: 1,
        tagName: tag.toUpperCase(),
        nodeName: tag.toUpperCase(),
        children: [] as MiniElement[],
        childNodes: [] as any[],
        attributes: {} as Record<string, string>,
        style: {} as Record<string, any>,
        _listeners: {} as Record<string, Array<(ev: any) => void>>,
        ownerDocument: doc,
        parentNode: null as any,
        open: false,
        files: null as File[] | null,
        showModal(this: MiniElement) {
          this.open = true;
          this.setAttribute("open", "");
        },
        close(this: MiniElement) {
          this.open = false;
          this.removeAttribute("open");
        },
        focus(this: MiniElement) {
          doc.activeElement = this;
        },
        getBoundingClientRect() {
          return { top: 0, left: 0, width: 600, height: 400 };
        },
        get options(): MiniElement[] {
          return this.querySelectorAll("option");
        },
        get textContent(): string {
          if (this.childNodes.length === 0) return this._textContent ?? "";
          return this.childNodes
            .map((c: any) => (c.nodeType === 3 ? c.nodeValue : c.nodeType === 1 ? c.textContent : ""))
            .join("");
        },
        set textContent(val: string) {
          this._textContent = String(val);
          this.children = [];
          this.childNodes = val === "" ? [] : [doc.createTextNode(String(val))];
          if (this.childNodes[0]) this.childNodes[0].parentNode = this;
        },
        appendChild(this: MiniElement, child: any) {
          if (child.nodeType === 11) {
            for (const c of [...child.childNodes]) this.appendChild(c);
            return child;
          }
          child.parentNode = this;
          if (child.nodeType === 1) this.children.push(child);
          this.childNodes.push(child);
          return child;
        },
        insertBefore(this: MiniElement, child: any, ref: any) {
          if (child.nodeType === 11) {
            for (const c of [...child.childNodes]) this.insertBefore(c, ref);
            return child;
          }
          const idx = ref ? this.childNodes.indexOf(ref) : -1;
          if (idx === -1) return this.appendChild(child);
          child.parentNode = this;
          this.childNodes.splice(idx, 0, child);
          this.children = this.childNodes.filter((c: any) => c.nodeType === 1);
          return child;
        },
        removeChild(this: MiniElement, child: any) {
          this.children = this.children.filter((c: any) => c !== child);
          this.childNodes = this.childNodes.filter((c: any) => c !== child);
          child.parentNode = null;
          return child;
        },
        setAttribute(this: MiniElement, k: string, v: string) {
          this.attributes[k] = String(v);
          if (k === "class") this.className = String(v);
          if (k === "id") this.id = String(v);
          if (k === "disabled") this.disabled = true;
          if (k === "value") this.value = String(v);
          if (k === "type") this.type = String(v);
          if (k === "name") this.name = String(v);
        },
        getAttribute(this: MiniElement, k: string) {
          if (k === "class") return this.className ?? this.attributes[k] ?? null;
          if (k === "id") return this.id ?? this.attributes[k] ?? null;
          return k in this.attributes ? this.attributes[k] : null;
        },
        removeAttribute(this: MiniElement, k: string) {
          delete this.attributes[k];
          if (k === "disabled") this.disabled = false;
        },
        addEventListener(this: MiniElement, type: string, fn: (ev: any) => void) {
          (this._listeners[type] ||= []).push(fn);
        },
        removeEventListener(this: MiniElement, type: string, fn: (ev: any) => void) {
          this._listeners[type] = (this._listeners[type] || []).filter((f: any) => f !== fn);
        },
        attachEvent() {},
        detachEvent() {},
        dispatchEvent(this: MiniElement, ev: any) {
          ev.target = ev.target || this;
          ev.currentTarget = this;
          ev.preventDefault = ev.preventDefault || (() => {});
          ev.stopPropagation = ev.stopPropagation || (() => {});
          for (const fn of this._listeners[ev.type] || []) fn(ev);
          if (this.parentNode && ev.bubbles !== false) this.parentNode.dispatchEvent(ev);
          return true;
        },
        contains(this: MiniElement, el: any) {
          return el === this || this.children.some((c: any) => c.contains(el));
        },
        querySelectorAll(this: MiniElement, selector: string) {
          const matches: MiniElement[] = [];
          const matchNode = (el: MiniElement): boolean => {
            if (selector.startsWith("[") && selector.endsWith("]")) {
              const inner = selector.slice(1, -1);
              const eqIdx = inner.indexOf("=");
              if (eqIdx === -1) return el.getAttribute(inner) !== null;
              const attr = inner.slice(0, eqIdx);
              const val = inner.slice(eqIdx + 1).replace(/^["']|["']$/g, "");
              return el.getAttribute(attr) === val;
            }
            if (selector.startsWith(".")) {
              const cls = selector.slice(1);
              return (el.className || "").split(/\s+/).includes(cls);
            }
            if (selector.startsWith("#")) {
              return el.id === selector.slice(1);
            }
            return el.tagName.toLowerCase() === selector.toLowerCase();
          };
          const visit = (el: MiniElement) => {
            for (const child of el.children) {
              if (matchNode(child)) matches.push(child);
              visit(child);
            }
          };
          visit(this);
          return matches;
        },
        querySelector(this: MiniElement, selector: string) {
          return this.querySelectorAll(selector)[0] || null;
        },
      };
      const node = Object.defineProperties(
        new FakeHTMLElement(),
        Object.getOwnPropertyDescriptors(descriptorSource)
      ) as unknown as MiniElement;
      return node;
    },
  };
  return doc;
}

async function flushMountedPromises(rounds = 6) {
  for (let i = 0; i < rounds; i += 1) {
    await act(async () => {
      await Promise.resolve();
    });
  }
}

function makeProfile(overrides: Partial<CandidateProfile> = {}): CandidateProfile {
  return {
    profile_id: "prof-1",
    profile_name: "Staff Backend Engineer",
    display_name: "Staff Backend Engineer",
    lifecycle: "active",
    creation_status: "succeeded",
    revision: 1,
    created_at: "2026-12-01T10:00:00Z",
    capabilities: {
      archive: true,
      restore: false,
      delete: false,
      use_for_run: true,
      edit: true,
    },
    ...overrides,
  };
}

function findButtonByText(container: MiniElement, label: string): MiniElement | undefined {
  return container.querySelectorAll("button").find((btn) => btn.textContent.trim() === label);
}

function setNativeValue(el: MiniElement, value: string) {
  const proto = Object.getPrototypeOf(el);
  const descriptor = Object.getOwnPropertyDescriptor(proto, "value");
  if (descriptor?.set) {
    descriptor.set.call(el, value);
  } else {
    el.value = value;
  }
}

function setNativeChecked(el: MiniElement, checked: boolean) {
  const proto = Object.getPrototypeOf(el);
  const descriptor = Object.getOwnPropertyDescriptor(proto, "checked");
  if (descriptor?.set) {
    descriptor.set.call(el, checked);
  } else {
    el.checked = checked;
  }
}

function changeTextInput(el: MiniElement, value: string) {
  el.dispatchEvent({ type: "focusin", bubbles: true });
  setNativeValue(el, value);
  el.dispatchEvent({ type: "input", bubbles: true });
  el.dispatchEvent({ type: "keyup", bubbles: true });
  el.dispatchEvent({ type: "change", bubbles: true });
  el.dispatchEvent({ type: "focusout", bubbles: true });
}

describe("NewRunDialog candidate profile loading and submission", () => {
  const prevDoc = globalThis.document;
  const prevWindow = globalThis.window;
  const prevIframe = (globalThis as any).HTMLIFrameElement;
  const prevActEnv = (globalThis as any).IS_REACT_ACT_ENVIRONMENT;
  let root: Root | null = null;

  beforeEach(() => {
    vi.restoreAllMocks();
  });

  afterEach(async () => {
    if (root) {
      const mountedRoot = root;
      root = null;
      await act(async () => {
        mountedRoot.unmount();
      });
    }
    globalThis.document = prevDoc;
    globalThis.window = prevWindow;
    (globalThis as any).HTMLIFrameElement = prevIframe;
    (globalThis as any).IS_REACT_ACT_ENVIRONMENT = prevActEnv;
  });

  function setupDom(): MiniElement {
    const doc = createMountedTestDom();
    globalThis.document = doc;
    globalThis.window = globalThis as any;
    (globalThis as any).HTMLIFrameElement = function HTMLIFrameElement() {};
    (globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;
    return doc.createElement("div");
  }

  it("filters profiles strictly by capabilities.use_for_run === true", () => {
    const eligible = makeProfile({ profile_id: "prof-eligible" });
    const disabled = makeProfile({
      profile_id: "prof-disabled",
      capabilities: { use_for_run: false, archive: true },
    });
    const missingFlag = makeProfile({
      profile_id: "prof-missing-flag",
      capabilities: { archive: true },
    });
    const missingCaps = {
      ...makeProfile({ profile_id: "prof-missing-caps" }),
      capabilities: undefined as any,
    };

    expect(
      filterEligibleRunProfiles([eligible, disabled, missingFlag, missingCaps]).map((p) => p.profile_id)
    ).toEqual(["prof-eligible"]);
  });

  it("shows loading state then populates eligible profiles without empty warning or retry", async () => {
    const container = setupDom();
    let resolveProfiles!: (value: any) => void;
    const getSpy = vi.spyOn(apiClient, "get").mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveProfiles = resolve;
        })
    );

    await act(async () => {
      root = createRoot(container as any);
      root.render(
        React.createElement(NewRunDialog, {
          open: true,
          onClose: () => {},
          onSuccess: () => {},
        })
      );
    });

    expect(getSpy).toHaveBeenCalledTimes(1);
    expect(getSpy).toHaveBeenCalledWith(
      "/candidate-profiles?view=active&page=1&page_size=50",
      expect.objectContaining({ signal: expect.any(Object) })
    );
    expect(container.textContent).toContain("Loading candidate profiles...");
    expect(container.querySelector('[data-testid="profile-empty-warning"]')).toBeNull();
    expect(container.querySelector('[data-testid="profile-load-error"]')).toBeNull();
    expect(findButtonByText(container, "Launch Run")?.disabled).toBe(true);

    resolveProfiles({
      status: 200,
      data: {
        data: [
          makeProfile({ profile_id: "prof-ineligible", profile_name: "Draft Profile", capabilities: { use_for_run: false } }),
          makeProfile({ profile_id: "prof-a", profile_name: "Primary Profile", revision: 2 }),
          makeProfile({ profile_id: "prof-b", profile_name: "Secondary Profile", revision: 1 }),
        ],
      },
    });
    await flushMountedPromises();

    const select = container.querySelector("#run-profile-select");
    expect(select).not.toBeNull();
    expect(select!.options.map((opt) => opt.value)).toEqual(["prof-a", "prof-b"]);
    expect(select!.options.find((opt) => opt.selected)?.value).toBe("prof-a");
    expect(container.textContent).not.toContain("Draft Profile");
    expect(container.querySelector('[data-testid="profile-empty-warning"]')).toBeNull();
    expect(container.querySelector('[data-testid="profile-load-error"]')).toBeNull();
    expect(findButtonByText(container, "Retry")).toBeUndefined();
    expect(findButtonByText(container, "Launch Run")?.disabled).toBe(false);
  });

  it("shows empty-profile warning only on successful empty or all-ineligible response", async () => {
    const container = setupDom();
    vi.spyOn(apiClient, "get")
      .mockResolvedValueOnce({
        status: 200,
        data: { data: [] },
      } as any)
      .mockResolvedValueOnce({
        status: 200,
        data: {
          data: [
            makeProfile({ profile_id: "prof-no-run", capabilities: { use_for_run: false } }),
            makeProfile({ profile_id: "prof-no-cap", capabilities: {} }),
          ],
        },
      } as any);

    await act(async () => {
      root = createRoot(container as any);
      root.render(
        React.createElement(NewRunDialog, {
          open: true,
          onClose: () => {},
          onSuccess: () => {},
        })
      );
    });
    await flushMountedPromises();

    expect(container.querySelector('[data-testid="profile-empty-warning"]')).not.toBeNull();
    expect(container.querySelector('[data-testid="profile-load-error"]')).toBeNull();
    expect(findButtonByText(container, "Retry")).toBeUndefined();
    expect(findButtonByText(container, "Launch Run")?.disabled).toBe(true);

    // Close and reopen -> second response has only ineligible profiles
    await act(async () => {
      root!.render(
        React.createElement(NewRunDialog, {
          open: false,
          onClose: () => {},
          onSuccess: () => {},
        })
      );
    });
    await act(async () => {
      root!.render(
        React.createElement(NewRunDialog, {
          open: true,
          onClose: () => {},
          onSuccess: () => {},
        })
      );
    });
    await flushMountedPromises();

    expect(container.querySelector('[data-testid="profile-empty-warning"]')).not.toBeNull();
    expect(container.querySelector("#run-profile-select")).toBeNull();
    expect(container.querySelector('[data-testid="profile-load-error"]')).toBeNull();
    expect(findButtonByText(container, "Launch Run")?.disabled).toBe(true);
  });

  it("shows actionable error without empty warning on request failure and retries while preserving all form inputs", async () => {
    const container = setupDom();
    const getSpy = vi.spyOn(apiClient, "get")
      .mockRejectedValueOnce(new Error("Failed to fetch"))
      .mockResolvedValueOnce({
        status: 200,
        data: {
          data: [makeProfile({ profile_id: "prof-recovered", profile_name: "Recovered Profile" })],
        },
      } as any);

    await act(async () => {
      root = createRoot(container as any);
      root.render(
        React.createElement(NewRunDialog, {
          open: true,
          onClose: () => {},
          onSuccess: () => {},
          initialScanIds: ["scan-keep-1"],
        })
      );
    });
    await flushMountedPromises();

    // Failure state: error + Retry shown, empty warning NOT shown, Launch Run disabled
    const loadError = container.querySelector('[data-testid="profile-load-error"]');
    expect(loadError).not.toBeNull();
    expect(loadError!.textContent).toContain("Failed to load Candidate Profiles.");
    expect(loadError!.textContent).toContain("Failed to fetch");
    expect(container.querySelector('[data-testid="profile-empty-warning"]')).toBeNull();
    expect(findButtonByText(container, "Launch Run")?.disabled).toBe(true);

    // User switches sourceMode to combined, uploads a file, keeps initial scan, and enters runName
    const combinedRadio = container
      .querySelectorAll("input")
      .find((el) => el.name === "sourceMode" && el.value === "combined");
    expect(combinedRadio).toBeDefined();
    await act(async () => {
      setNativeChecked(combinedRadio!, true);
      combinedRadio!.dispatchEvent({ type: "click", bubbles: true });
      combinedRadio!.dispatchEvent({ type: "change", bubbles: true });
    });

    const fileInput = container.querySelector("#run-jobs-file");
    expect(fileInput).not.toBeNull();
    const uploadedFile = new File(['[{"id":1}]'], "preserved-jobs.json", { type: "application/json" });
    await act(async () => {
      fileInput!.files = [uploadedFile];
      fileInput!.dispatchEvent({ type: "change", bubbles: true });
    });

    const runNameInput = container
      .querySelectorAll("input")
      .find((el) => el.attributes.placeholder === "Defaults to input source name");
    expect(runNameInput).toBeDefined();
    await act(async () => {
      changeTextInput(runNameInput!, "Custom Preserved Run");
    });

    // Click Retry
    const retryBtn = findButtonByText(container, "Retry");
    expect(retryBtn).toBeDefined();
    await act(async () => {
      retryBtn!.dispatchEvent({ type: "click", bubbles: true });
    });
    await flushMountedPromises();

    expect(getSpy).toHaveBeenCalledTimes(2);
    expect(container.querySelector('[data-testid="profile-load-error"]')).toBeNull();
    expect(
      container.querySelector("#run-profile-select")?.options.find((opt) => opt.selected)?.value
    ).toBe("prof-recovered");

    // Verify all user form inputs remained intact across Retry
    const combinedRadioAfter = container
      .querySelectorAll("input")
      .find((el) => el.name === "sourceMode" && el.value === "combined");
    expect(combinedRadioAfter?.checked).toBe(true);
    expect(container.textContent).toContain("Selected Scans (1)");
    expect(container.textContent).toContain("scan-keep-1");
    expect(container.querySelector("#run-jobs-file")?.files?.[0]?.name).toBe("preserved-jobs.json");
    const runNameAfter = container
      .querySelectorAll("input")
      .find((el) => el.attributes.placeholder === "Defaults to input source name");
    expect(runNameAfter?.value).toBe("Custom Preserved Run");
    expect(findButtonByText(container, "Launch Run")?.disabled).toBe(false);
  });

  it("does not show Retry on run submission errors", async () => {
    const container = setupDom();
    vi.spyOn(apiClient, "get").mockResolvedValueOnce({
      status: 200,
      data: {
        data: [makeProfile({ profile_id: "prof-sub" })],
      },
    } as any);
    vi.spyOn(apiClient, "post").mockRejectedValueOnce(
      new ApiClientError(400, "invalid_request", "Run submission failed.")
    );

    await act(async () => {
      root = createRoot(container as any);
      root.render(
        React.createElement(NewRunDialog, {
          open: true,
          onClose: () => {},
          onSuccess: () => {},
          initialScanIds: ["scan-1"],
        })
      );
    });
    await flushMountedPromises();

    const launchBtn = findButtonByText(container, "Launch Run");
    await act(async () => {
      launchBtn!.dispatchEvent({ type: "click", bubbles: true });
    });
    await flushMountedPromises();

    expect(container.textContent).toContain("Run submission failed.");
    expect(findButtonByText(container, "Retry")).toBeUndefined();
    expect(container.querySelector("#run-profile-select")).not.toBeNull();
  });

  it("does not restart profile loading or clear inputs when rerendered with unstable initialScanIds", async () => {
    const container = setupDom();
    const getSpy = vi.spyOn(apiClient, "get").mockResolvedValue({
      status: 200,
      data: {
        data: [makeProfile({ profile_id: "prof-stable" })],
      },
    } as any);

    await act(async () => {
      root = createRoot(container as any);
      root.render(
        React.createElement(NewRunDialog, {
          open: true,
          onClose: () => {},
          onSuccess: () => {},
        })
      );
    });
    await flushMountedPromises();
    expect(getSpy).toHaveBeenCalledTimes(1);

    const runNameInput = container
      .querySelectorAll("input")
      .find((el) => el.attributes.placeholder === "Defaults to input source name");
    await act(async () => {
      changeTextInput(runNameInput!, "Keep Me");
    });

    // Rerender with fresh [] array instances and omitted initialScanIds
    await act(async () => {
      root!.render(
        React.createElement(NewRunDialog, {
          open: true,
          onClose: () => {},
          onSuccess: () => {},
          initialScanIds: [],
        })
      );
    });
    await act(async () => {
      root!.render(
        React.createElement(NewRunDialog, {
          open: true,
          onClose: () => {},
          onSuccess: () => {},
          initialScanIds: [],
        })
      );
    });
    await flushMountedPromises();

    expect(getSpy).toHaveBeenCalledTimes(1);
    const runNameAfter = container
      .querySelectorAll("input")
      .find((el) => el.attributes.placeholder === "Defaults to input source name");
    expect(runNameAfter?.value).toBe("Keep Me");

    // Reopen with non-empty initialScanIds and rerender with a new array holding identical IDs
    await act(async () => {
      root!.render(
        React.createElement(NewRunDialog, {
          open: false,
          onClose: () => {},
          onSuccess: () => {},
        })
      );
    });
    await act(async () => {
      root!.render(
        React.createElement(NewRunDialog, {
          open: true,
          onClose: () => {},
          onSuccess: () => {},
          initialScanIds: ["scan-1", "scan-2"],
        })
      );
    });
    await flushMountedPromises();
    expect(getSpy).toHaveBeenCalledTimes(2);

    const runNameWithScans = container
      .querySelectorAll("input")
      .find((el) => el.attributes.placeholder === "Defaults to input source name");
    await act(async () => {
      changeTextInput(runNameWithScans!, "Scan Run");
    });

    await act(async () => {
      root!.render(
        React.createElement(NewRunDialog, {
          open: true,
          onClose: () => {},
          onSuccess: () => {},
          initialScanIds: ["scan-1", "scan-2"],
        })
      );
    });
    await flushMountedPromises();

    expect(getSpy).toHaveBeenCalledTimes(2);
    const runNameWithScansAfter = container
      .querySelectorAll("input")
      .find((el) => el.attributes.placeholder === "Defaults to input source name");
    expect(runNameWithScansAfter?.value).toBe("Scan Run");
  });

  it("aborts superseded requests on close/reopen and ignores stale out-of-order responses", async () => {
    const container = setupDom();
    const signals: AbortSignal[] = [];
    const resolvers: Array<(value: any) => void> = [];
    const rejectors: Array<(reason?: unknown) => void> = [];

    vi.spyOn(apiClient, "get").mockImplementation((_url, options) => {
      if (options?.signal) {
        signals.push(options.signal);
      }
      return new Promise((resolve, reject) => {
        resolvers.push(resolve);
        rejectors.push(reject);
      });
    });

    // First open -> Request 1 in flight
    await act(async () => {
      root = createRoot(container as any);
      root.render(
        React.createElement(NewRunDialog, {
          open: true,
          onClose: () => {},
          onSuccess: () => {},
        })
      );
    });
    expect(signals).toHaveLength(1);
    expect(signals[0].aborted).toBe(false);

    // Close dialog -> Request 1 signal is aborted
    await act(async () => {
      root!.render(
        React.createElement(NewRunDialog, {
          open: false,
          onClose: () => {},
          onSuccess: () => {},
        })
      );
    });
    expect(signals[0].aborted).toBe(true);

    // Reopen dialog -> Request 2 in flight
    await act(async () => {
      root!.render(
        React.createElement(NewRunDialog, {
          open: true,
          onClose: () => {},
          onSuccess: () => {},
        })
      );
    });
    expect(signals).toHaveLength(2);
    expect(signals[1].aborted).toBe(false);

    // Request 2 resolves first with fresh profile
    resolvers[1]({
      status: 200,
      data: { data: [makeProfile({ profile_id: "prof-fresh", profile_name: "Fresh Profile" })] },
    });
    await flushMountedPromises();

    expect(
      container.querySelector("#run-profile-select")?.options.find((opt) => opt.selected)?.value
    ).toBe("prof-fresh");

    // Request 1 resolves late (ignoring abort) with stale profile -> must be ignored
    resolvers[0]({
      status: 200,
      data: { data: [makeProfile({ profile_id: "prof-stale", profile_name: "Stale Profile" })] },
    });
    await flushMountedPromises();

    expect(
      container.querySelector("#run-profile-select")?.options.find((opt) => opt.selected)?.value
    ).toBe("prof-fresh");
    expect(container.textContent).not.toContain("Stale Profile");

    // Reopen again -> Request 3 in flight, Request 2 cannot overwrite, and stale rejection is also ignored
    await act(async () => {
      root!.render(
        React.createElement(NewRunDialog, {
          open: false,
          onClose: () => {},
          onSuccess: () => {},
        })
      );
    });
    await act(async () => {
      root!.render(
        React.createElement(NewRunDialog, {
          open: true,
          onClose: () => {},
          onSuccess: () => {},
        })
      );
    });
    expect(signals).toHaveLength(3);

    // Close & reopen quickly so Request 3 is also stale vs Request 4
    await act(async () => {
      root!.render(
        React.createElement(NewRunDialog, {
          open: false,
          onClose: () => {},
          onSuccess: () => {},
        })
      );
    });
    await act(async () => {
      root!.render(
        React.createElement(NewRunDialog, {
          open: true,
          onClose: () => {},
          onSuccess: () => {},
        })
      );
    });
    expect(signals).toHaveLength(4);
    expect(signals[2].aborted).toBe(true);

    resolvers[3]({
      status: 200,
      data: { data: [makeProfile({ profile_id: "prof-latest", profile_name: "Latest Profile" })] },
    });
    await flushMountedPromises();
    expect(
      container.querySelector("#run-profile-select")?.options.find((opt) => opt.selected)?.value
    ).toBe("prof-latest");

    // Late rejection from superseded Request 3 must NOT overwrite Request 4's loaded state
    rejectors[2](new Error("Stale failure"));
    await flushMountedPromises();

    expect(container.querySelector('[data-testid="profile-load-error"]')).toBeNull();
    expect(
      container.querySelector("#run-profile-select")?.options.find((opt) => opt.selected)?.value
    ).toBe("prof-latest");
  });

  it("retains selected eligible profile identity when submitting a run", async () => {
    const container = setupDom();
    const onSuccess = vi.fn();
    const onClose = vi.fn();

    vi.spyOn(apiClient, "get").mockResolvedValueOnce({
      status: 200,
      data: {
        data: [
          makeProfile({ profile_id: "prof-blocked", profile_name: "Blocked", capabilities: { use_for_run: false } }),
          makeProfile({ profile_id: "prof-1", profile_name: "Profile One" }),
          makeProfile({ profile_id: "prof-2", profile_name: "Profile Two" }),
        ],
      },
    } as any);

    const postSpy = vi.spyOn(apiClient, "post").mockResolvedValueOnce({
      status: 201,
      data: { data: { run_id: "run-created-99" } },
    } as any);

    await act(async () => {
      root = createRoot(container as any);
      root.render(
        React.createElement(NewRunDialog, {
          open: true,
          onClose,
          onSuccess,
          initialScanIds: ["scan-42"],
        })
      );
    });
    await flushMountedPromises();

    const select = container.querySelector("#run-profile-select");
    expect(select).not.toBeNull();
    expect(select!.options.map((opt) => opt.value)).toEqual(["prof-1", "prof-2"]);

    await act(async () => {
      select!.value = "prof-2";
      select!.dispatchEvent({ type: "change", bubbles: true });
    });

    const launchBtn = findButtonByText(container, "Launch Run");
    await act(async () => {
      launchBtn!.dispatchEvent({ type: "click", bubbles: true });
    });
    await flushMountedPromises();

    expect(postSpy).toHaveBeenCalledTimes(1);
    const [url, formData] = postSpy.mock.calls[0];
    expect(url).toBe("/runs");
    expect(formData).toBeInstanceOf(FormData);
    expect((formData as FormData).get("profile_id")).toBe("prof-2");
    expect((formData as FormData).getAll("scan_ids")).toEqual(["scan-42"]);
    expect(onSuccess).toHaveBeenCalledWith("run-created-99");
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("retains selected eligible profile identity when submitting an uploaded jobs file", async () => {
    const container = setupDom();
    const onSuccess = vi.fn();

    vi.spyOn(apiClient, "get").mockResolvedValueOnce({
      status: 200,
      data: {
        data: [
          makeProfile({ profile_id: "prof-first", profile_name: "First Eligible" }),
          makeProfile({ profile_id: "prof-chosen", profile_name: "Chosen Eligible" }),
        ],
      },
    } as any);

    const postSpy = vi.spyOn(apiClient, "post").mockResolvedValueOnce({
      status: 201,
      data: { data: { run_id: "run-upload-7" } },
    } as any);

    await act(async () => {
      root = createRoot(container as any);
      root.render(
        React.createElement(NewRunDialog, {
          open: true,
          onClose: () => {},
          onSuccess,
        })
      );
    });
    await flushMountedPromises();

    const select = container.querySelector("#run-profile-select");
    await act(async () => {
      select!.value = "prof-chosen";
      select!.dispatchEvent({ type: "change", bubbles: true });
    });

    const fileInput = container.querySelector("#run-jobs-file");
    const uploadedFile = new File(['[{"title":"Engineer"}]'], "batch.json", { type: "application/json" });
    await act(async () => {
      fileInput!.files = [uploadedFile];
      fileInput!.dispatchEvent({ type: "change", bubbles: true });
    });

    const launchBtn = findButtonByText(container, "Launch Run");
    await act(async () => {
      launchBtn!.dispatchEvent({ type: "click", bubbles: true });
    });
    await flushMountedPromises();

    expect(postSpy).toHaveBeenCalledTimes(1);
    const [url, formData] = postSpy.mock.calls[0];
    expect(url).toBe("/runs");
    expect((formData as FormData).get("profile_id")).toBe("prof-chosen");
    expect((formData as FormData).get("run_name")).toBe("batch");
    expect(((formData as FormData).get("jobs_file") as File)?.name).toBe("batch.json");
    expect(onSuccess).toHaveBeenCalledWith("run-upload-7");
  });

  it("explains single-run rejection semantics, selected inputs, and processing time before launch", async () => {
    const container = setupDom();
    vi.spyOn(apiClient, "get").mockResolvedValueOnce({
      status: 200,
      data: {
        data: [makeProfile({ profile_id: "prof-guide", profile_name: "Principal Engineer", revision: 3 })],
      },
    } as any);

    await act(async () => {
      root = createRoot(container as any);
      root.render(
        React.createElement(NewRunDialog, {
          open: true,
          onClose: () => {},
          onSuccess: () => {},
          initialScanIds: ["scan-alpha", "scan-beta"],
        })
      );
    });
    await flushMountedPromises();

    const text = container.textContent;
    expect(text).toContain("one run is accepted at a time");
    expect(text).toContain("rejected");
    expect(text).toContain("not queued");
    expect(text).toContain("Principal Engineer");
    expect(text).toContain("2 selected scans");
    expect(text).toContain("processing time");
  });

  it("uses a responsive stacked/auto-fit guidance card layout so policy copy wraps naturally", async () => {
    const container = setupDom();
    vi.spyOn(apiClient, "get").mockResolvedValueOnce({
      status: 200,
      data: {
        data: [makeProfile({ profile_id: "prof-guide", profile_name: "Principal Engineer", revision: 3 })],
      },
    } as any);

    await act(async () => {
      root = createRoot(container as any);
      root.render(
        React.createElement(NewRunDialog, {
          open: true,
          onClose: () => {},
          onSuccess: () => {},
        })
      );
    });
    await flushMountedPromises();

    const dialog = container.querySelector(".new-run-dialog");
    expect(dialog).not.toBeNull();

    const guidance = container.querySelector('[data-testid="run-launch-guidance"]');
    expect(guidance).not.toBeNull();
    const classes = (guidance?.className || "").split(/\s+/);
    expect(classes).toContain("notice");
    expect(classes).toContain("info");
    expect(classes).toContain("new-run-guidance");

    const items = guidance?.querySelectorAll(".new-run-guidance-item") || [];
    expect(items).toHaveLength(2);
    expect(items[0].textContent).toContain("Execution policy:");
    expect(items[1].textContent).toContain("Selected inputs & processing time:");
    expect(items[1].style.marginTop).toBeUndefined();

    const css = readFileSync(resolve(__dirname, "../styles/main.css"), "utf8");
    expect(css).toMatch(
      /\.new-run-dialog\s+\.new-run-guidance\s*\{[^}]*display:\s*grid;[^}]*grid-template-columns:\s*repeat\(auto-fit,\s*minmax\(min\(100%,\s*280px\),\s*1fr\)\);/s
    );
    expect(css).toMatch(
      /\.new-run-dialog\s+\.new-run-guidance-item\s*\{[^}]*min-width:\s*0;[^}]*overflow-wrap:\s*break-word;/s
    );
  });

  it("handles machine-readable busy rejection without message matching or navigating", async () => {
    const container = setupDom();
    const onSuccess = vi.fn();
    const onClose = vi.fn();

    vi.spyOn(apiClient, "get").mockResolvedValueOnce({
      status: 200,
      data: { data: [makeProfile({ profile_id: "prof-busy" })] },
    } as any);

    // Opaque message that does NOT mention "busy" or "running" so message matching cannot work
    const postSpy = vi.spyOn(apiClient, "post").mockRejectedValueOnce(
      new ApiClientError(409, "http_409", "Conflict from executor.")
    );

    await act(async () => {
      root = createRoot(container as any);
      root.render(
        React.createElement(NewRunDialog, {
          open: true,
          onClose,
          onSuccess,
          initialScanIds: ["scan-1"],
        })
      );
    });
    await flushMountedPromises();

    const launchBtn = findButtonByText(container, "Launch Run");
    await act(async () => {
      launchBtn!.dispatchEvent({ type: "click", bubbles: true });
    });
    await flushMountedPromises();

    expect(postSpy).toHaveBeenCalledTimes(1);
    expect(onSuccess).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();
    expect(findButtonByText(container, "Launch Run")?.disabled).toBe(false);
    expect(container.textContent).toContain("rejected");
    expect(container.textContent).toContain("not queued");
    expect(container.textContent).toContain("one run is accepted at a time");
  });

  it("never navigates on error responses that include a run_id in details and settles uncertain transport errors without auto-resubmit", async () => {
    const container = setupDom();
    const onSuccess = vi.fn();
    const onClose = vi.fn();
    const onCheckRuns = vi.fn();

    vi.spyOn(apiClient, "get").mockResolvedValueOnce({
      status: 200,
      data: { data: [makeProfile({ profile_id: "prof-uncertain" })] },
    } as any);

    // 1. 503 error with run_id in details must NOT navigate to details
    const postSpy = vi.spyOn(apiClient, "post")
      .mockRejectedValueOnce(
        new ApiClientError(
          503,
          "run_enqueue_failed",
          "Run was created but could not be queued.",
          "Check Runs before retrying.",
          undefined,
          { data: { run_id: "run-failed-enqueue" } }
        )
      )
      // 2. Network transport failure must settle loading, tell user to check Runs before deliberate retry, and never auto-resubmit
      .mockRejectedValueOnce(new TypeError("Failed to fetch"))
      // 3. 2xx response missing confirmed run_id must NOT navigate
      .mockResolvedValueOnce({
        status: 201,
        data: { data: {} },
      } as any);

    await act(async () => {
      root = createRoot(container as any);
      root.render(
        React.createElement(NewRunDialog, {
          open: true,
          onClose,
          onSuccess,
          onCheckRuns,
          initialScanIds: ["scan-1"],
        })
      );
    });
    await flushMountedPromises();

    const launchBtn = findButtonByText(container, "Launch Run");
    await act(async () => {
      launchBtn!.dispatchEvent({ type: "click", bubbles: true });
    });
    await flushMountedPromises();

    expect(postSpy).toHaveBeenCalledTimes(1);
    expect(onSuccess).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();
    expect(findButtonByText(container, "Launch Run")?.disabled).toBe(false);
    expect(container.textContent).toContain("Check Runs");

    // Deliberate second submit hits network transport error
    await act(async () => {
      findButtonByText(container, "Launch Run")!.dispatchEvent({ type: "click", bubbles: true });
    });
    await flushMountedPromises();

    expect(postSpy).toHaveBeenCalledTimes(2);
    expect(onSuccess).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();
    expect(findButtonByText(container, "Launch Run")?.disabled).toBe(false);
    expect(container.textContent).toContain("Check Runs");
    expect(container.textContent).toContain("Failed to fetch");

    // Deliberate third submit returns 201 without confirmed run_id
    await act(async () => {
      findButtonByText(container, "Launch Run")!.dispatchEvent({ type: "click", bubbles: true });
    });
    await flushMountedPromises();

    expect(postSpy).toHaveBeenCalledTimes(3);
    expect(onSuccess).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();
    expect(findButtonByText(container, "Launch Run")?.disabled).toBe(false);

    const checkRunsLink = container.querySelectorAll("a").find((link) => link.textContent === "Check Runs");
    expect(checkRunsLink).toBeDefined();
    await act(async () => {
      checkRunsLink!.dispatchEvent({ type: "click", bubbles: true });
    });
    expect(onCheckRuns).toHaveBeenCalledTimes(1);
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("keeps an in-flight launch protected when dismissal or reopening is attempted", async () => {
    const container = setupDom();
    const onSuccess = vi.fn();
    const onClose = vi.fn();
    let resolveLaunch!: (value: any) => void;
    const getSpy = vi.spyOn(apiClient, "get").mockResolvedValue({
      status: 200,
      data: { data: [makeProfile({ profile_id: "prof-pending" })] },
    } as any);
    const postSpy = vi.spyOn(apiClient, "post").mockImplementation(
      () => new Promise((resolve) => { resolveLaunch = resolve; }) as any
    );

    const renderDialog = (open: boolean) => {
      root!.render(React.createElement(NewRunDialog, {
        open,
        onClose,
        onSuccess,
        initialScanIds: ["scan-1"],
      }));
    };

    await act(async () => {
      root = createRoot(container as any);
      renderDialog(true);
    });
    await flushMountedPromises();

    await act(async () => {
      findButtonByText(container, "Launch Run")!.dispatchEvent({ type: "click", bubbles: true });
    });
    expect(postSpy).toHaveBeenCalledTimes(1);
    expect(findButtonByText(container, "Triggering...")?.disabled).toBe(true);

    const dialog = container.querySelector("dialog")!;
    await act(async () => {
      dialog.dispatchEvent({ type: "cancel", bubbles: false });
      dialog.dispatchEvent({ type: "mousedown", bubbles: false, clientX: 800, clientY: 500 });
      dialog.dispatchEvent({ type: "click", bubbles: false, clientX: 800, clientY: 500 });
    });
    expect(onClose).not.toHaveBeenCalled();

    await act(async () => renderDialog(false));
    await flushMountedPromises();
    await act(async () => renderDialog(true));
    await flushMountedPromises();
    expect(findButtonByText(container, "Triggering...")?.disabled).toBe(true);
    expect(postSpy).toHaveBeenCalledTimes(1);
    expect(getSpy).toHaveBeenCalled();

    await act(async () => {
      resolveLaunch({ status: 201, data: { data: { run_id: "run-pending" } } });
      await Promise.resolve();
    });
    await flushMountedPromises();

    expect(onSuccess).toHaveBeenCalledWith("run-pending");
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(postSpy).toHaveBeenCalledTimes(1);
  });
});
