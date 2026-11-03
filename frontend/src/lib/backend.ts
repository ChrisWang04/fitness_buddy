// Where the FitnessBuddy backend lives and how to authenticate to it.
//
// Every API route used to resolve this on its own, and they drifted apart: the
// sections and agents routes read only the legacy VALUE_CANVAS_API_URL_* names,
// so with just NEXT_PUBLIC_API_URL set they called "undefined/...". Keep this the
// single place that decides. (The VALUE_CANVAS_* names are template leftovers but
// are still the live variable names in the deployment config, so they stay.)

export function getBackendUrl(): string | undefined {
  const isLocal = process.env.NEXT_PUBLIC_API_ENV === 'local';
  return (
    process.env.NEXT_PUBLIC_API_URL ||
    (isLocal
      ? process.env.VALUE_CANVAS_API_URL_LOCAL
      : process.env.VALUE_CANVAS_API_URL_PRODUCTION)
  );
}

export function backendAuthHeaders(): Record<string, string> {
  const token = process.env.VALUE_CANVAS_API_TOKEN;
  return token ? { Authorization: `Bearer ${token}` } : {};
}
