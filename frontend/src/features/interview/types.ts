export type PlanStatus = {
  id: number
  resume_id: number
  status: 'queued' | 'running' | 'complete' | 'failed'
  error: string | null
  created_at: string
  completed_at: string | null
}

export type PlanPreparation = {
  retryable?: boolean
  eligible: boolean
  reason: string | null
  latest: PlanStatus | null
  available: PlanStatus | null
}

export type InterviewMessage = {
  id: string
  role: 'user' | 'assistant'
  content: string
  created_at: string
  question_id?: string
  request_id?: string
  main_question_id?: string | null
  kind?: 'main_question' | 'follow_up' | 'end'
}

export type InterviewExamination = {
  questions: {
    id: string
    dimension_id: string
    objective: string
    question: string
    pending_points: string[]
  }[]
}

export type InterviewSession = {
  id: string
  resume_id: number
  status: 'preparing' | 'ready' | 'active' | 'ending' | 'ended' | 'failed'
  access_token?: string
  error: string | null
  started_at: string | null
  deadline_at: string | null
  ended_at: string | null
  end_reason: string | null
  rounds: number
  messages: InterviewMessage[]
  examination?: InterviewExamination | null
  inflight: boolean
  review_status: string
  review_reason: string | null
  review: InterviewReview | null
  server_now: string
}

export type ReviewTask = {
  status: 'queued' | 'running' | 'complete' | 'failed'
  error: string | null
  result: {
    overall_review?: string
    overall_score?: number | null
    score_reason?: string | null
    dimensions?: { dimension: string; assessed: boolean; score: number | null; review: string | null }[]
    question_reviews?: { question_id: string; review: string }[]
    main_question_reviews?: { main_question_id: string; review: string }[]
  } | null
}
export type InterviewReview = { tasks: { assessment: ReviewTask; questions: ReviewTask } }
export type InterviewHistory = { items: InterviewSession[]; has_more: boolean }
