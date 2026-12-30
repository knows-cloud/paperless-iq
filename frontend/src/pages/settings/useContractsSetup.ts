/** Data of the Contracts tab: the document types and what Paperless still lacks. */
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../../api";

/** `active`: the tab is open. Nothing is requested before that. */
export function useContractsSetup(active: boolean) {
  const qc = useQueryClient();
  const types = useQuery({ queryKey: ["docTypes"], queryFn: api.getDocumentTypes, retry: false, enabled: active });
  const status = useQuery({ queryKey: ["contractSetup"], queryFn: api.getContractSetup, retry: false, enabled: active });
  const create = useMutation({
    mutationFn: api.createContractSetup,
    // Also after an error: some items may have been created before it.
    onSettled: () => Promise.all(
      ["contractSetup", "customFields", "tags"].map(key => qc.invalidateQueries({ queryKey: [key] })),
    ),
  });
  return {
    documentTypes: types.data ?? [],
    documentTypesFailed: types.isError,
    status: status.data,
    error: (create.error ?? status.error)?.message ?? null,
    creating: create.isPending,
    create: () => create.mutate(),
  };
}

export type ContractsSetup = ReturnType<typeof useContractsSetup>;
