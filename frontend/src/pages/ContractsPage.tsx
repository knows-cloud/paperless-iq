import { useState } from "react";
import { Alert, Anchor, Button, Group, Pagination, Select, Stack, Text, Title } from "@mantine/core";
import { keepPreviousData, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { api, ApiError, type ContractEdits, type ContractProposal, type ContractProposalStatus } from "../api";
import { BackfillPanel } from "./contracts/BackfillPanel";
import { EMPTY_DRAFT, withConflicts, type Draft } from "./contracts/draft";
import { GapsPanel } from "./contracts/GapsPanel";
import { ProposalCard } from "./contracts/ProposalCard";

const STATUSES: ContractProposalStatus[] = ["pending", "accepted", "rejected", "failed"];
type Filter = ContractProposalStatus | "all";

interface Decision {
  proposal: ContractProposal;
  /** ``null`` rejects. */
  edits: ContractEdits | null;
}

/** The fields a refused accept names as changed by hand, else none. */
function changedByHand(error: Error): string[] {
  if (!(error instanceof ApiError) || error.code !== "changed_by_hand") return [];
  return (error.detail as { fields: string[] }).fields;
}

// A run that picks another target document makes it another proposal to decide.
const draftKey = (p: ContractProposal) => `${p.id}:${p.document_id}`;

export default function ContractsPage({ enabled, canApprove, showGaps = false }: {
  enabled: boolean; canApprove: boolean; showGaps?: boolean;
}) {
  const { t } = useTranslation();
  if (!enabled) {
    return (
      <Stack gap="md">
        <Title order={2}>{t("nav.contracts")}</Title>
        <Alert variant="light">
          {t("contracts.page.disabled")} <Anchor href="#settings" inherit>{t("contracts.page.toSettings")}</Anchor>
        </Alert>
      </Stack>
    );
  }
  return <Review canApprove={canApprove} showGaps={showGaps} />;
}

function Review({ canApprove, showGaps }: { canApprove: boolean; showGaps: boolean }) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const [filter, setFilter] = useState<Filter>("pending");
  const [page, setPage] = useState(1);
  const [drafts, setDrafts] = useState<Record<string, Draft>>({});

  const statusQ = useQuery({ queryKey: ["status"], queryFn: api.getStatus });
  const paperlessUrl = (statusQ.data?.paperless_public_url || statusQ.data?.paperless_url || "").replace(/\/$/, "");
  const proposals = useQuery({
    queryKey: ["contract-proposals", filter, page],
    queryFn: () => api.getContractProposals(filter === "all" ? null : filter, page),
    placeholderData: keepPreviousData,
  });

  const decide = useMutation({
    mutationFn: ({ proposal, edits }: Decision) =>
      edits
        ? api.acceptContractProposal(proposal.id, proposal.updated_at, edits)
        : api.rejectContractProposal(proposal.id, proposal.updated_at),
    // A later run may reopen the same proposal: it must not inherit what was typed for this one.
    onSuccess: (_, { proposal }) => setDrafts(all => {
      const { [draftKey(proposal)]: _done, ...rest } = all;
      return rest;
    }),
    onError: (error, { proposal }) => {
      const fields = changedByHand(error);
      if (!fields.length) return;
      const key = draftKey(proposal);
      setDrafts(all => ({ ...all, [key]: withConflicts(all[key] ?? EMPTY_DRAFT, fields) }));
      setPage(1); // the refreshed proposal is now the last updated one
    },
    // Returned: stays pending, so nothing can be decided on the old data.
    onSettled: () => queryClient.invalidateQueries({ queryKey: ["contract-proposals"] }),
  });

  const data = proposals.data;
  const pages = data ? Math.max(1, Math.ceil(data.total / data.page_size)) : 1;
  if (data && !proposals.isPlaceholderData && page > pages) setPage(pages); // the last page emptied

  const show = (next: Filter, nextPage = 1) => {
    setFilter(next);
    setPage(nextPage);
    decide.reset();
  };

  const refused = decide.error && !changedByHand(decide.error).length ? decide.error.message : null;
  const refusedProposal = decide.variables?.proposal;
  const refusedIsShown = !!data?.items.some(p => p.id === refusedProposal?.id);

  return (
    <Stack gap="md">
      <Title order={2}>{t("nav.contracts")}</Title>
      <BackfillPanel canApprove={canApprove} />
      {showGaps && <GapsPanel />}
      <Select
        label={t("contracts.page.filter")}
        data={[...STATUSES, "all"].map(s => ({ value: s, label: t(`contracts.status.${s}`) }))}
        value={filter}
        onChange={v => v && show(v as Filter)}
        allowDeselect={false}
        maw={240}
      />
      {refused && !refusedIsShown && refusedProposal && (
        <Alert color="red" variant="light">
          <Group gap="sm">
            <Text size="sm">{refusedProposal.correspondent_name ?? t("contracts.review.noCorrespondent")}: {refused}</Text>
            {/* A failed write moves the proposal out of the pending list. */}
            {filter === "pending" && decide.error instanceof ApiError && decide.error.status === 502 && (
              <Button variant="default" size="compact-sm" onClick={() => show("failed")}>
                {t("contracts.page.showFailed")}
              </Button>
            )}
          </Group>
        </Alert>
      )}
      {proposals.error && <Alert color="red" variant="light">{proposals.error.message}</Alert>}
      {proposals.isLoading && <Text size="sm">{t("common.loading")}</Text>}
      {data?.items.length === 0 && <Text size="sm" c="dimmed">{t("contracts.page.empty")}</Text>}
      {data?.items.map(proposal => {
        const key = draftKey(proposal);
        return (
          <ProposalCard
            key={key}
            proposal={proposal}
            draft={drafts[key] ?? EMPTY_DRAFT}
            onDraft={draft => setDrafts(all => ({ ...all, [key]: draft }))}
            canApprove={canApprove}
            paperlessUrl={paperlessUrl}
            busy={decide.isPending || proposals.isPlaceholderData}
            error={refusedProposal?.id === proposal.id ? refused : null}
            onAccept={edits => decide.mutate({ proposal, edits })}
            onReject={() => decide.mutate({ proposal, edits: null })}
          />
        );
      })}
      {pages > 1 && <Pagination total={pages} value={page} onChange={next => show(filter, next)} />}
    </Stack>
  );
}
