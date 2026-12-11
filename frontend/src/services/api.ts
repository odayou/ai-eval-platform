import axios from 'axios';

const api = axios.create({ baseURL: '/api' });

// ======================== LLM Config ========================

export const listLLMConfigs = () => api.get('/llm-configs').then(r => r.data);
export const createLLMConfig = (data: any) => api.post('/llm-configs', data).then(r => r.data);
export const updateLLMConfig = (id: number, data: any) => api.put(`/llm-configs/${id}`, data).then(r => r.data);
export const deleteLLMConfig = (id: number) => api.delete(`/llm-configs/${id}`);
export const testLLMConfig = (id: number) => api.post(`/llm-configs/${id}/test`).then(r => r.data);
export const testLLMConfigDraft = (data: any) => api.post('/llm-configs/test-draft', data).then(r => r.data);

// ======================== Dataset ========================

export const listDatasets = () => api.get('/datasets').then(r => r.data);
export const createDataset = (data: any) => api.post('/datasets', data).then(r => r.data);
export const getDataset = (id: number) => api.get(`/datasets/${id}`).then(r => r.data);
export const deleteDataset = (id: number) => api.delete(`/datasets/${id}`);
export const updateDataset = (id: number, data: { name?: string; description?: string; field_schema?: any[] }) =>
  api.put(`/datasets/${id}`, data).then(r => r.data);
export const cloneDataset = (id: number, payload?: { name?: string; include_rows?: boolean }) =>
  api.post(`/datasets/${id}/clone`, payload || {}).then(r => r.data);
export interface DatasetRowFilters {
  row_id?: number | null;
  row_index?: number | null;
  search?: string;
  field_filters?: Record<string, string>;
}

export const listDatasetRows = (
  id: number,
  page = 1,
  pageSize = 20,
  filters: DatasetRowFilters = {},
) => {
  const fieldFilters = filters.field_filters && Object.keys(filters.field_filters).length
    ? JSON.stringify(filters.field_filters)
    : undefined;
  return api.get(`/datasets/${id}/rows`, {
    params: {
      page,
      page_size: pageSize,
      row_id: filters.row_id ?? undefined,
      row_index: filters.row_index ?? undefined,
      search: filters.search?.trim() || undefined,
      field_filters: fieldFilters,
    },
  }).then(r => r.data);
};
export const checkDatasetRowIds = (id: number, ids: number[]) =>
  api.post<{ valid: number[]; invalid: number[] }>(`/datasets/${id}/check-row-ids`, { ids }).then(r => r.data);
export const createDatasetRow = (id: number, data: any) =>
  api.post(`/datasets/${id}/rows`, data).then(r => r.data);
export const deleteDatasetRow = (id: number, rowId: number) =>
  api.delete(`/datasets/${id}/rows/${rowId}`);
export const cloneDatasetRow = (id: number, rowId: number, count = 1) =>
  api.post(`/datasets/${id}/rows/${rowId}/clone`, { count }).then(r => r.data);
export const updateDatasetRow = (id: number, rowId: number, data: any) =>
  api.put(`/datasets/${id}/rows/${rowId}`, { data }).then(r => r.data);
export const importDataset = (id: number, file: File) => {
  const fd = new FormData();
  fd.append('file', file);
  return api.post(`/datasets/${id}/import`, fd).then(r => r.data);
};
export const exportDataset = (id: number, format: 'csv' | 'json') =>
  api.get(`/datasets/${id}/export`, { params: { format }, responseType: 'blob' }).then(r => ({
    blob: r.data as Blob,
    contentDisposition: r.headers['content-disposition'] as string | undefined,
    contentType: r.headers['content-type'] as string | undefined,
  }));

// ======================== RAG Dataset Jobs ========================

export const listRagDatasetJobs = () => api.get('/rag-dataset-jobs').then(r => r.data);
export const createRagDatasetJob = (data: any) => api.post('/rag-dataset-jobs', data).then(r => r.data);
export const getRagDatasetJob = (id: number) => api.get(`/rag-dataset-jobs/${id}`).then(r => r.data);
export const uploadRagDatasetJobDocuments = (id: number, files: File[]) => {
  const fd = new FormData();
  files.forEach((file) => fd.append('files', file));
  return api.post(`/rag-dataset-jobs/${id}/documents`, fd).then(r => r.data);
};
export const listRagDatasetJobChunks = (id: number, documentId?: number) =>
  api.get(`/rag-dataset-jobs/${id}/chunks`, { params: documentId ? { document_id: documentId } : undefined }).then(r => r.data);
export const listRagDatasetJobSamples = (id: number, page = 1, pageSize = 20, status?: string) =>
  api.get(`/rag-dataset-jobs/${id}/samples`, { params: { page, page_size: pageSize, status } }).then(r => r.data);
export const startRagDatasetJob = (id: number) => api.post(`/rag-dataset-jobs/${id}/start`).then(r => r.data);
export const retryFailedRagDatasetJob = (id: number) => api.post(`/rag-dataset-jobs/${id}/retry-failed`).then(r => r.data);

// ======================== Metric ========================

export const listMetrics = async () => {
  const first = await api.get('/metrics', { params: { page: 1, page_size: 100 } }).then(r => r.data);
  if (Array.isArray(first)) return first;

  const firstItems = first?.items || [];
  const total = Number(first?.total || firstItems.length);
  const pageSize = Number(first?.page_size || firstItems.length || 100);
  if (!total || firstItems.length >= total || !pageSize) return firstItems;

  const pageCount = Math.ceil(total / pageSize);
  const restPages = await Promise.all(
    Array.from({ length: pageCount - 1 }, (_, index) =>
      api.get('/metrics', { params: { page: index + 2, page_size: pageSize } }).then(r => r.data)
    )
  );
  return [
    ...firstItems,
    ...restPages.flatMap((page) => (Array.isArray(page) ? page : page?.items || [])),
  ];
};
export const createMetric = (data: any) => api.post('/metrics', data).then(r => r.data);
export const updateMetric = (id: number, data: any) => api.put(`/metrics/${id}`, data).then(r => r.data);
export const deleteMetric = (id: number) => api.delete(`/metrics/${id}`);

// ======================== Endpoint Targets ========================

export const listEndpointTargets = () => api.get('/endpoint-targets').then(r => r.data);
export const listCustomParsers = () => api.get('/endpoint-targets/parsers').then(r => r.data);
export const getCustomParser = (name: string) => api.get(`/endpoint-targets/parsers/${name}`).then(r => r.data);
export const createCustomParser = (data: { name: string; code: string }) => api.post('/endpoint-targets/parsers', data).then(r => r.data);
export const updateCustomParser = (name: string, data: { code: string }) => api.put(`/endpoint-targets/parsers/${name}`, data).then(r => r.data);
export const deleteCustomParser = (name: string) => api.delete(`/endpoint-targets/parsers/${name}`);
export const testCustomParser = (data: { name?: string; code?: string; raw_text: string; parsed_response?: string }) => api.post('/endpoint-targets/parsers/test', data).then(r => r.data);
export const createEndpointTarget = (data: any) => api.post('/endpoint-targets', data).then(r => r.data);
export const updateEndpointTarget = (id: number, data: any) => api.put(`/endpoint-targets/${id}`, data).then(r => r.data);
export const deleteEndpointTarget = (id: number) => api.delete(`/endpoint-targets/${id}`);
export const cloneEndpointTarget = (id: number) =>
  api.post(`/endpoint-targets/${id}/clone`).then(r => r.data);
export const testEndpointTarget = (id: number, data: any) => api.post(`/endpoint-targets/${id}/test`, data).then(r => r.data);

// ======================== Scenario ========================

export const listScenarios = () => api.get('/scenarios').then(r => r.data);
export const createScenario = (data: any) => api.post('/scenarios', data).then(r => r.data);
export const updateScenario = (id: number, data: any) => api.put(`/scenarios/${id}`, data).then(r => r.data);
export const getScenario = (id: number) => api.get(`/scenarios/${id}`).then(r => r.data);
export const deleteScenario = (id: number) => api.delete(`/scenarios/${id}`);
export const getPresetScenarios = () => api.get('/scenarios/presets').then(r => r.data);

// ======================== Evaluation ========================

export const listEvaluations = () => api.get('/evaluations').then(r => r.data);
export const createEvaluation = (data: any) => api.post('/evaluations', data).then(r => r.data);
export const updateEvaluation = (id: number, data: any) => api.put(`/evaluations/${id}`, data).then(r => r.data);
export const startEvaluation = (id: number) => api.post(`/evaluations/${id}/start`).then(r => r.data);
export const debugEvaluation = (data: any) => api.post('/evaluations/debug', data).then(r => r.data);
export const getEvaluation = (id: number) => api.get(`/evaluations/${id}`).then(r => r.data);
export const getEvaluationLogs = (id: number) => api.get(`/evaluations/${id}/logs`).then(r => r.data);
export const cancelEvaluation = (id: number) => api.post(`/evaluations/${id}/cancel`);
export const testEvaluationEndpoint = (data: any) => api.post('/evaluations/test-endpoint', data).then(r => r.data);

// ======================== Report ========================

export const listReports = (params?: any) =>
  api.get('/reports', { params }).then(r => r.data);
export const getReportSummary = (evalId: number) =>
  api.get(`/reports/${evalId}/summary`).then(r => r.data);
export const getReportRows = (evalId: number, page = 1, pageSize = 20, status?: string) =>
  api.get(`/reports/${evalId}/rows`, { params: { page, page_size: pageSize, status } }).then(r => r.data);
export const getReportRowDetail = (evalId: number, rowId: number) =>
  api.get(`/reports/${evalId}/rows/${rowId}`).then(r => r.data);
export const updateReportRowReview = (evalId: number, rowId: number, data: any) =>
  api.patch(`/reports/${evalId}/rows/${rowId}/review`, data).then(r => r.data);
export const compareReport = (evalId: number, baselineEvalId: number) =>
  api.get(`/reports/${evalId}/compare`, { params: { baseline_eval_id: baselineEvalId } }).then(r => r.data);
export const exportReportDetail = (evalId: number, format: 'csv' | 'json', status?: string) =>
  api.get(`/reports/${evalId}/export`, {
    params: { format, status: status || undefined },
    responseType: 'blob',
  }).then(r => ({
    blob: r.data as Blob,
    contentDisposition: r.headers['content-disposition'] as string | undefined,
  }));

// ======================== Blind Test ========================

export const listBlindTests = () => api.get('/blind-tests').then(r => r.data);
export const createBlindTest = (data: any) => api.post('/blind-tests', data).then(r => r.data);
export const getBlindTest = (id: number) => api.get(`/blind-tests/${id}`).then(r => r.data);
export const getBlindTestSummary = (id: number) => api.get(`/blind-tests/${id}/summary`).then(r => r.data);
export const getBlindTestRows = (id: number, page = 1, pageSize = 20, status?: string) =>
  api.get(`/blind-tests/${id}/rows`, { params: { page, page_size: pageSize, status } }).then(r => r.data);
export const voteBlindTestRow = (id: number, rowId: number, data: any) =>
  api.post(`/blind-tests/${id}/rows/${rowId}/vote`, data).then(r => r.data);
export const cancelBlindTest = (id: number) => api.post(`/blind-tests/${id}/cancel`).then(r => r.data);
export const testBlindTestTarget = (data: any) => api.post('/blind-tests/test-target', data).then(r => r.data);

// ======================== Prompt Optimization ========================

export const listGatePolicies = () => api.get('/optimization/gate-policies').then(r => r.data);
export const createGatePolicy = (data: any) => api.post('/optimization/gate-policies', data).then(r => r.data);
export const updateGatePolicy = (id: number, data: any) => api.put(`/optimization/gate-policies/${id}`, data).then(r => r.data);

export const listPromptVersions = (campaignId?: number) =>
  api.get('/optimization/prompt-versions', { params: campaignId ? { campaign_id: campaignId } : undefined }).then(r => r.data);
export const createPromptVersion = (data: any) => api.post('/optimization/prompt-versions', data).then(r => r.data);

export const listOptimizationCampaigns = () => api.get('/optimization/campaigns').then(r => r.data);
export const createOptimizationCampaign = (data: any) => api.post('/optimization/campaigns', data).then(r => r.data);

export const previewOptimizationPrompt = (data: {
  subject_endpoint_id: number;
  dev_baseline_eval_id?: number | null;
  prompt_field_path?: string | null;
}) => api.post('/optimization/prompt-preview', data).then(r => r.data);
export const getOptimizationCampaign = (id: number) => api.get(`/optimization/campaigns/${id}`).then(r => r.data);
export const updateOptimizationCampaign = (id: number, data: any) =>
  api.put(`/optimization/campaigns/${id}`, data).then(r => r.data);
export const getOptimizationCostEstimate = (id: number) =>
  api.get(`/optimization/campaigns/${id}/cost-estimate`).then(r => r.data);
export const iterateOptimizationCampaign = (id: number, data: any) =>
  api.post(`/optimization/campaigns/${id}/iterate`, data).then(r => r.data);
export const acceptPromptPatch = (id: number, data: any) =>
  api.post(`/optimization/campaigns/${id}/prompt-patches/accept`, data).then(r => r.data);
export const startIterationEvaluation = (campaignId: number, iterationId: number) =>
  api.post(`/optimization/campaigns/${campaignId}/iterations/${iterationId}/evaluate`).then(r => r.data);
export const getAnnotationReadiness = (id: number) =>
  api.get(`/optimization/campaigns/${id}/annotation-readiness`).then(r => r.data);
export const getAnnotationWorkbenchRows = (
  campaignId: number,
  params: {
    iteration_id?: number | null;
    page: number;
    page_size: number;
    result: string;
    attribution: string;
    annotation_status: string;
  },
) => api.get(`/optimization/campaigns/${campaignId}/annotation-rows`, { params }).then(r => r.data);
export const getOptimizationIteration = (campaignId: number, iterationId: number) =>
  api.get(`/optimization/campaigns/${campaignId}/iterations/${iterationId}`).then(r => r.data);
export const refreshOptimizationIteration = (campaignId: number, iterationId: number) =>
  api.post(`/optimization/campaigns/${campaignId}/iterations/${iterationId}/refresh`).then(r => r.data);
export const decideOptimizationIteration = (campaignId: number, iterationId: number, data: any) =>
  api.post(`/optimization/campaigns/${campaignId}/iterations/${iterationId}/decide`, data).then(r => r.data);
export const confirmOptimizationAnnotations = (campaignId: number, data: any) =>
  api.post(`/optimization/campaigns/${campaignId}/annotations/confirm`, data).then(r => r.data);
export const saveOptimizationAnnotations = (campaignId: number, data: any) =>
  api.post(`/optimization/campaigns/${campaignId}/annotations`, data).then(r => r.data);
export const publishOptimizationCampaign = (id: number, data: any = {}) =>
  api.post(`/optimization/campaigns/${id}/publish`, data).then(r => r.data);
export const rollbackOptimizationCampaign = (id: number, data: any = {}) =>
  api.post(`/optimization/campaigns/${id}/rollback`, data).then(r => r.data);
export const startOptimizationAutoLoop = (id: number) =>
  api.post(`/optimization/campaigns/${id}/auto-loop/start`).then(r => r.data);
export const stopOptimizationAutoLoop = (id: number) =>
  api.post(`/optimization/campaigns/${id}/auto-loop/stop`).then(r => r.data);

export default api;
