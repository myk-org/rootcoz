import { BrowserRouter, Routes, Route, Navigate } from 'react-router-dom'

import { AuthProvider } from '@/lib/AuthProvider'
import { SSEProvider } from '@/lib/SSEProvider'
import { Layout } from '@/components/layout/Layout'
import { ProtectedRoute } from '@/components/shared/ProtectedRoute'

import { RegisterPage } from '@/pages/RegisterPage'
import { DeviceApprovalPage } from '@/pages/DeviceApprovalPage'
import { DashboardPage } from '@/pages/DashboardPage'
import { StatusPage } from '@/pages/StatusPage'
import { SettingsPage } from '@/pages/SettingsPage'
import { HistoryPage } from '@/pages/HistoryPage'
import { ReportPage } from '@/pages/ReportPage'
import { PrDiffReviewPage } from '@/pages/PrDiffReviewPage'
import { ChatPage } from '@/pages/ChatPage'
import { TestHistoryPage } from '@/pages/TestHistoryPage'
import { UsersPage } from '@/pages/UsersPage'
import { TokenUsagePage } from '@/pages/TokenUsagePage'
import { UserTokenUsagePage } from '@/pages/UserTokenUsagePage'
import { MentionsPage } from '@/pages/MentionsPage'
import { NewAnalysisPage } from '@/pages/NewAnalysisPage'
import { PendingApprovalPage } from '@/pages/PendingApprovalPage'
import { ServerSettingsPage } from '@/pages/ServerSettingsPage'
import { AdminChatPage } from '@/pages/AdminChatPage'
import { ReportsPage } from '@/pages/ReportsPage'
import { LogsPage } from '@/pages/LogsPage'
import { AdminTranscriptsPage } from '@/pages/AdminTranscriptsPage'
import { AdminAuditPage } from '@/pages/AdminAuditPage'
import { AdminServerStatusPage } from '@/pages/AdminServerStatusPage'

export default function App() {
  return (
    <AuthProvider>
      <BrowserRouter basename="/">
        <SSEProvider>
        <Routes>
          <Route path="/login" element={<RegisterPage />} />
          <Route
            path="/login/device"
            element={
              <ProtectedRoute>
                <DeviceApprovalPage />
              </ProtectedRoute>
            }
          />
          <Route path="/pending" element={<PendingApprovalPage />} />
          <Route
            path="/results/:jobId/pr-diff/:draftId"
            element={
              <ProtectedRoute reviewerOnly>
                <PrDiffReviewPage />
              </ProtectedRoute>
            }
          />
          <Route element={<Layout />}>
            <Route index element={<ProtectedRoute><DashboardPage /></ProtectedRoute>} />
            <Route path="/dashboard" element={<Navigate to="/" replace />} />
            <Route path="/new-analysis" element={<ProtectedRoute operatorOnly><NewAnalysisPage /></ProtectedRoute>} />
            <Route path="/history" element={<ProtectedRoute><HistoryPage /></ProtectedRoute>} />
            <Route path="/usage" element={<ProtectedRoute><UserTokenUsagePage /></ProtectedRoute>} />
            <Route path="/reports" element={<ProtectedRoute reportsAccess><ReportsPage /></ProtectedRoute>} />
            <Route path="/history/test/:testName" element={<ProtectedRoute><TestHistoryPage /></ProtectedRoute>} />
            <Route path="/mentions" element={<ProtectedRoute reviewerOnly><MentionsPage /></ProtectedRoute>} />
            <Route path="/results/:jobId" element={<ProtectedRoute><ReportPage /></ProtectedRoute>} />
            <Route path="/chat/:jobId" element={<ProtectedRoute reviewerOnly><ChatPage /></ProtectedRoute>} />
            <Route path="/status/:jobId" element={<ProtectedRoute><StatusPage /></ProtectedRoute>} />
            <Route path="/settings" element={<ProtectedRoute><SettingsPage /></ProtectedRoute>} />
            <Route path="/admin/users" element={<ProtectedRoute adminOnly><UsersPage /></ProtectedRoute>} />
            <Route path="/admin/token-usage" element={<ProtectedRoute adminOnly><TokenUsagePage /></ProtectedRoute>} />
            <Route path="/admin/settings" element={<ProtectedRoute adminOnly><ServerSettingsPage /></ProtectedRoute>} />
            <Route path="/admin/chat" element={<ProtectedRoute adminOnly><AdminChatPage /></ProtectedRoute>} />
            <Route path="/admin/logs" element={<ProtectedRoute adminOnly><LogsPage /></ProtectedRoute>} />
            <Route path="/admin/audit" element={<ProtectedRoute adminOnly><AdminAuditPage /></ProtectedRoute>} />
            <Route path="/admin/transcripts" element={<ProtectedRoute adminOnly><AdminTranscriptsPage /></ProtectedRoute>} />
            <Route path="/admin/server-status" element={<ProtectedRoute adminOnly><AdminServerStatusPage /></ProtectedRoute>} />
          </Route>
        </Routes>
        </SSEProvider>
      </BrowserRouter>
    </AuthProvider>
  )
}
