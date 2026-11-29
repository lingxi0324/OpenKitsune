// Vitest setup: import jest-dom matchers so React component tests can use
// .toBeInTheDocument() / .toHaveTextContent() / etc. on jsdom nodes.
import "@testing-library/jest-dom/vitest";
import { configure } from "@testing-library/react";

// React Testing Library defaults to a 1s budget for findBy*/waitFor, which is
// tuned for running a single file. The whole suite runs 70 files in parallel
// (CI runners have 2 cores), so chained async UI flows — fetch mock, error
// render, account-status fetch, re-render — legitimately exceed 1s with no
// assertion regression. Budget at the suite level instead of loosening tests.
configure({ asyncUtilTimeout: 3000 });
