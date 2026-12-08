import { Component, type ErrorInfo, type ReactNode } from "react";
import { Alert, Button, Text } from "@mantine/core";
import { useTranslation } from "react-i18next";

function Fallback({ error, onReset }: { error: Error; onReset: () => void }) {
  const { t } = useTranslation();
  return (
    <Alert color="red" variant="light" title={t("common.renderError.title")}>
      <Text size="sm" mb="sm">{t("common.renderError.body")}</Text>
      <Text size="xs" c="dimmed" ff="monospace" mb="sm">{error.message}</Text>
      <Button size="xs" variant="light" onClick={onReset}>{t("common.renderError.retry")}</Button>
    </Alert>
  );
}

/** Keeps a render error in one part of a page from blanking the whole app. */
export class ErrorBoundary extends Component<{ children: ReactNode }, { error: Error | null }> {
  state: { error: Error | null } = { error: null };

  static getDerivedStateFromError(error: Error) {
    return { error };
  }

  componentDidCatch(error: Error, info: ErrorInfo) {
    console.error("Render error", error, info.componentStack);
  }

  render() {
    if (this.state.error) return <Fallback error={this.state.error} onReset={() => this.setState({ error: null })} />;
    return this.props.children;
  }
}
